"""ShiftsService on migrated PostgreSQL, with a small Skjenke: Skjenkegruppen above Stjernesalen
and Grøndahls. Friday shifts 20:00-03:00 with one skiftleder and two skjenker places."""

from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, time
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.courses.errors import (
    CourseRequirementAccessDeniedError,
    InvalidCourseRequirementModeError,
)
from app.db.session import reset_request_session, set_request_session
from app.domain.qualifications.tables import PlaceKind, QualificationStatus
from app.domain.shifts.errors import (
    AbsenceApprovalRequiredError,
    WishChangedError,
    AgeRequirementNotMetError,
    ShiftCancelledError,
    ShiftStartedError,
    ConfirmationRequiredError,
    GroupNotEnabledError,
    NotFoundError,
    NotQualifiedWarning,
    PrerequisiteOverriddenWarning,
    InvalidInputError,
    NotPermittedError,
    OverlappingShiftError,
    PlaceTakenError,
    PrerequisiteNotMetError,
    ShiftUncoveredWarning,
    UncoveredReason,
    WeekChangedError,
    WeekNotPublishedError,
    WishedCannotWarning,
)
from app.domain.shifts.models import Actor, ApprovalTarget, GroupSettings, Template
from app.domain.shifts.repository import ShiftsRepository
from app.domain.shifts.rules import OSLO
from app.domain.shifts.service import ShiftsService
from app.domain.shifts.service_week import _copied_times
from app.domain.shifts.tables import WeekState, WishAnswer
from tests.e2e.conftest import requires_e2e_database

pytestmark = requires_e2e_database

SKJENKE, STJERNESALEN, GRONDAHLS = 1, 2, 3
KARI, OLA, EVEN, SARA = 10, 11, 12, 13
BRANNKURS = 1
WEEK = date(2027, 1, 11)
FRIDAY = date(2027, 1, 15)
NOW = datetime(2027, 1, 4, 12, 0, tzinfo=OSLO)
ADMIN = Actor(auth_user_id=uuid4(), is_admin=True)


def at(day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(2027, 1, day, hour, minute, tzinfo=OSLO)


@pytest_asyncio.fixture
async def session(e2e_engine, clean_database):
    async with e2e_engine.begin() as conn:
        await conn.execute(text("TRUNCATE public.shift_venues, public.courses RESTART IDENTITY CASCADE"))
    async with AsyncSession(e2e_engine) as session, session.begin():
        await _seed(session)
        token = set_request_session(session)
        try:
            yield session
        finally:
            reset_request_session(token)


async def _seed(session) -> None:
    await session.execute(text("""
        INSERT INTO public.groups (id, slug, name, is_active, active_through_semester, parent_group_id)
        VALUES (1, 'skjenke', 'Skjenkegruppen', true, 20271, NULL),
               (2, 'stjernesalen', 'Stjernesalen', true, 20271, 1),
               (3, 'grondahls', 'Grøndahls', true, 20271, 1)
    """))
    await session.execute(text("""
        INSERT INTO public.volunteer_records (id, first_name, last_name, gender, birth_date, created_at)
        VALUES (10, 'Kari', 'B', 'U', '2000-01-01', now()), (11, 'Ola', 'N', 'U', '2000-01-01', now()),
               (12, 'Even', 'M', 'U', '2000-01-01', now()), (13, 'Sara', 'H', 'U', '2000-01-01', now())
    """))
    await session.execute(text("""
        INSERT INTO public.assignment_roles (id, name, group_id, penguin_points)
        VALUES (1, 'Barista', 2, 1), (2, 'Pubdyr', 3, 1)
    """))
    await session.execute(text("""
        INSERT INTO public.role_assignments (volunteer_id, group_id, role_id, semester, contract_signed)
        VALUES (10, 2, 1, 20271, true), (11, 3, 2, 20271, true), (12, 2, 1, 20271, true),
               (13, 2, 1, 20271, true)
    """))
    # Skjenker on Skjenkegruppen counts in every bar; Even is skiftleder in Stjernesalen.
    await session.execute(text("""
        INSERT INTO public.volunteer_qualifications (volunteer_id, group_id, place_kind, status)
        VALUES (10, 1, 'skjenker', 'approved'), (11, 1, 'skjenker', 'approved'),
               (12, 2, 'skiftleder', 'approved'), (13, 1, 'skjenker', 'in_training')
    """))
    await session.execute(text("""
        INSERT INTO public.courses (id, name) VALUES (1, 'Brannkurs')
    """))
    await session.execute(text(
        "INSERT INTO public.group_course_requirements (course_id, group_id) VALUES (1, 1)"
    ))
    await session.execute(text("""
        INSERT INTO public.course_completions (volunteer_id, course_id, completed_semester)
        VALUES (10, 1, 20262), (11, 1, 20262), (12, 1, 20262)
    """))
    await session.execute(text(
        "INSERT INTO public.shift_venues (id, name, min_age) VALUES (1, 'Stjernesalen', NULL)"
    ))


async def _setup_stjernesalen(service: ShiftsService) -> None:
    await service.save_group_settings(GroupSettings(STJERNESALEN, True, SKJENKE), ADMIN)
    await service.save_template(
        Template(
            template_id=None,
            group_id=STJERNESALEN,
            venue_id=1,
            title="Kveld",
            weekday=4,
            start_time=time(20),
            end_time=time(3),
            active=True,
            places=[PlaceKind.SKIFTLEDER, PlaceKind.SKJENKER, PlaceKind.SKJENKER],
        ),
        ADMIN,
    )
    await service.generate_shifts(STJERNESALEN, WEEK, date(2027, 1, 24), ADMIN)


async def _places(service: ShiftsService) -> dict[str, int]:
    week = await service.get_week(STJERNESALEN, WEEK, ADMIN)
    places = week.shifts[0].places
    return {"skiftleder": places[0].place_id, "skjenker1": places[1].place_id,
            "skjenker2": places[2].place_id, "shift": week.shifts[0].shift_id}


async def _approval_target(service, place_id, group=GRONDAHLS):
    week = await service.get_week(group, WEEK, ADMIN)
    name = next(g.name for g in await service.list_manageable_groups(ADMIN) if g.group_id == group)
    shift, place = next(
        (s, p) for s in week.shifts for p in s.places if p.place_id == place_id
    )
    return ApprovalTarget(
        group, name, shift.shift_id, shift.starts_at, shift.ends_at,
        place_id, place.position, place.place_kind, week.version,
    )


def _service() -> ShiftsService:
    return ShiftsService(ShiftsRepository(), clock=lambda: NOW)


async def test_generating_twice_creates_each_shift_once(session) -> None:
    service = _service()
    await _setup_stjernesalen(service)

    again = await service.generate_shifts(STJERNESALEN, WEEK, date(2027, 1, 24), ADMIN)

    assert again.created == []
    assert len(again.skipped) == 2
    week = await service.get_week(STJERNESALEN, WEEK, ADMIN)
    assert [s.starts_at for s in week.shifts] == [at(15, 20)]
    assert week.shifts[0].ends_at == at(16, 3)
    assert [p.place_kind for p in week.shifts[0].places] == [
        PlaceKind.SKIFTLEDER, PlaceKind.SKJENKER, PlaceKind.SKJENKER
    ]


async def test_a_leader_places_and_the_board_shows_warnings(session) -> None:
    service = _service()
    await _setup_stjernesalen(service)
    places = await _places(service)

    result = await service.place_volunteer(places["skiftleder"], EVEN, ADMIN)

    assert ShiftUncoveredWarning(
        places["shift"], at(15, 20), at(16, 3), UncoveredReason.ALONE
    ) in result.warnings
    await service.place_volunteer(places["skjenker1"], KARI, ADMIN)
    week = await service.get_week(STJERNESALEN, WEEK, ADMIN)
    assert week.state is WeekState.DRAFT
    assert week.shifts[0].warnings == []
    assert [p.placements[0].name for p in week.shifts[0].places[:2]] == ["Even M", "Kari B"]


async def test_someone_from_another_bar_in_the_pool_can_be_placed(session) -> None:
    service = _service()
    await _setup_stjernesalen(service)
    places = await _places(service)

    await service.place_volunteer(places["skjenker1"], OLA, ADMIN)

    pool = await service.get_pool(STJERNESALEN, WEEK, ADMIN)
    assert [m.name for m in pool][-1] == "Ola N"  # other bars last
    ola = next(m for m in pool if m.volunteer_id == OLA)
    assert ola.shifts_this_week == 1
    assert ola.member_of_name == "Grøndahls"


async def test_missing_course_refuses_unless_a_leader_overrides(session) -> None:
    service = _service()
    await _setup_stjernesalen(service)
    places = await _places(service)

    with pytest.raises(ConfirmationRequiredError) as asked:
        await service.place_volunteer(places["skjenker1"], SARA, ADMIN)
    assert [type(r) for r in asked.value.reasons] == [PrerequisiteNotMetError]
    result = await service.place_volunteer(places["skjenker1"], SARA, ADMIN, override=True)

    assert result.placement.volunteer_id == SARA
    assert PrerequisiteOverriddenWarning(places["skjenker1"], SARA, BRANNKURS) in result.warnings


async def test_volunteers_take_places_only_in_published_weeks_and_their_wish_becomes_can(
    session,
) -> None:
    service = _service()
    await _setup_stjernesalen(service)
    places = await _places(service)
    kari = Actor(auth_user_id=uuid4(), volunteer_id=KARI)
    await service.set_wishes(KARI, [(places["shift"], WishAnswer.CANNOT)], kari)

    with pytest.raises(WeekNotPublishedError):
        await service.place_volunteer(places["skjenker1"], KARI, kari)
    await service.publish_week(STJERNESALEN, WEEK, ADMIN)
    free = await service.list_free_places(KARI, WEEK, FRIDAY, kari)
    # One row per place kind: the skiftleder place and the two skjenker places.
    assert sorted((row.place_kind.value, row.free) for row in free) == [
        ("skiftleder", 1), ("skjenker", 2)
    ]
    await service.place_volunteer(places["skjenker1"], KARI, kari)

    pool = await service.get_pool(STJERNESALEN, WEEK, ADMIN)
    assert next(m for m in pool if m.volunteer_id == KARI).wishes == {
        places["shift"]: WishAnswer.CAN
    }
    with pytest.raises(NotPermittedError):
        await service.place_volunteer(places["skjenker2"], OLA, kari)


async def test_a_volunteer_cannot_check_a_place_outside_their_own_bar(session) -> None:
    service = _service()
    await _setup_stjernesalen(service)
    places = await _places(service)
    await service.publish_week(STJERNESALEN, WEEK, ADMIN)
    ola = Actor(auth_user_id=uuid4(), volunteer_id=OLA)

    with pytest.raises(NotPermittedError):
        await service.check_placement(places["skjenker1"], OLA, ola)
    result = await service.check_placement(places["skjenker1"], OLA, ADMIN)

    assert result.refusals == []


async def test_a_want_set_after_publishing_is_a_request_on_the_board(session) -> None:
    service = _service()
    await _setup_stjernesalen(service)
    places = await _places(service)
    kari = Actor(auth_user_id=uuid4(), volunteer_id=KARI)
    # Kari wanted the shift before the week was published: an ordinary answer.
    await service.set_wishes(KARI, [(places["shift"], WishAnswer.WANT)], kari)
    await service.publish_week(STJERNESALEN, WEEK, ADMIN)
    week = await service.get_week(STJERNESALEN, WEEK, ADMIN)
    assert week.shifts[0].requested_by == []

    # Sara asks for it after publishing, as the app does.
    await ShiftsRepository().set_wish(SARA, places["shift"], WishAnswer.WANT.value)
    week = await service.get_week(STJERNESALEN, WEEK, ADMIN)
    assert week.shifts[0].requested_by == [SARA]

    # Once she is placed, she is no longer asking.
    await service.place_volunteer(places["skjenker1"], SARA, ADMIN, override=True)
    week = await service.get_week(STJERNESALEN, WEEK, ADMIN)
    assert week.shifts[0].requested_by == []


async def test_moving_someone_placed_without_a_course_asks_the_leader_again(session) -> None:
    service = _service()
    await _setup_stjernesalen(service)
    places = await _places(service)
    placed = await service.place_volunteer(places["skjenker1"], SARA, ADMIN, override=True)

    with pytest.raises(ConfirmationRequiredError):
        await service.move_placement(placed.placement.placement_id, places["skjenker2"], ADMIN)
    moved = await service.move_placement(
        placed.placement.placement_id, places["skjenker2"], ADMIN, override=True
    )

    assert moved.placement.place_id == places["skjenker2"]
    assert PrerequisiteOverriddenWarning(places["skjenker2"], SARA, BRANNKURS) in moved.warnings


async def test_a_leader_placing_someone_who_has_the_week_off_gets_a_red_warning(session) -> None:
    service = _service()
    await _setup_stjernesalen(service)
    places = await _places(service)
    await service.set_week_off(KARI, WEEK, True, ADMIN)

    result = await service.place_volunteer(places["skjenker1"], KARI, ADMIN)

    assert WishedCannotWarning(places["skjenker1"], KARI, week_off=True) in result.warnings


async def test_two_people_share_a_place_and_overlap_is_refused(session) -> None:
    service = _service()
    await _setup_stjernesalen(service)
    places = await _places(service)
    ola = await service.place_volunteer(places["skjenker1"], OLA, ADMIN)
    await service.set_placement_times(ola.placement.placement_id, None, at(15, 21), ADMIN)

    with pytest.raises(PlaceTakenError):
        await service.place_volunteer(places["skjenker1"], KARI, ADMIN)
    kari = await service.place_volunteer(places["skjenker2"], KARI, ADMIN)
    with pytest.raises(PlaceTakenError):
        await service.move_placement(kari.placement.placement_id, places["skjenker1"], ADMIN)


async def test_only_a_leader_sets_partial_times(session) -> None:
    service = _service()
    await _setup_stjernesalen(service)
    places = await _places(service)
    placed = await service.place_volunteer(places["skjenker1"], KARI, ADMIN)
    kari = Actor(auth_user_id=uuid4(), volunteer_id=KARI)

    with pytest.raises(NotPermittedError):
        await service.set_placement_times(placed.placement.placement_id, at(15, 21), None, kari)
    with pytest.raises(InvalidInputError):
        await service.set_placement_times(placed.placement.placement_id, at(15, 19), None, ADMIN)


async def test_both_arriving_at_21_gives_nobody_on_the_shift(session) -> None:
    service = _service()
    await _setup_stjernesalen(service)
    places = await _places(service)
    even = await service.place_volunteer(places["skiftleder"], EVEN, ADMIN)
    kari = await service.place_volunteer(places["skjenker1"], KARI, ADMIN)
    await service.set_placement_times(even.placement.placement_id, at(15, 21), None, ADMIN)

    result = await service.set_placement_times(kari.placement.placement_id, at(15, 21), None, ADMIN)

    assert ShiftUncoveredWarning(
        places["shift"], at(15, 20), at(15, 21), UncoveredReason.NOBODY
    ) in result.warnings


async def _setup_grondahls(service: ShiftsService) -> None:
    await service.save_group_settings(GroupSettings(GRONDAHLS, True, SKJENKE), ADMIN)
    await service.save_template(
        Template(None, GRONDAHLS, 1, "Kveld", 4, time(22), time(2), True,
                 [PlaceKind.SKIFTLEDER, PlaceKind.SKJENKER]),
        ADMIN,
    )
    await service.generate_shifts(GRONDAHLS, WEEK, FRIDAY, ADMIN)


async def test_a_shift_elsewhere_at_the_same_time_is_refused(session) -> None:
    service = _service()
    await _setup_stjernesalen(service)
    await _setup_grondahls(service)
    places = await _places(service)
    await service.place_volunteer(places["skjenker1"], OLA, ADMIN)
    grondahls = await service.get_week(GRONDAHLS, WEEK, ADMIN)

    with pytest.raises(OverlappingShiftError):
        await service.place_volunteer(grondahls.shifts[0].places[1].place_id, OLA, ADMIN)


async def test_reported_absence_still_blocks_a_shift_one_picks_at_the_same_time(session) -> None:
    service = _service()
    await _setup_stjernesalen(service)
    await service.save_template(
        Template(None, STJERNESALEN, 1, "Sen kveld", 4, time(22), time(2), True,
                 [PlaceKind.SKIFTLEDER, PlaceKind.SKJENKER]),
        ADMIN,
    )
    await service.generate_shifts(STJERNESALEN, WEEK, FRIDAY, ADMIN)
    places = await _places(service)
    kari = await service.place_volunteer(places["skjenker1"], KARI, ADMIN)
    await service.report_absence(kari.placement.placement_id, Actor(None, volunteer_id=KARI))
    week = await service.get_week(STJERNESALEN, WEEK, ADMIN)
    late = next(s for s in week.shifts if s.title == "Sen kveld").places[1].place_id

    # Kari still answers for her absent shift until someone takes it.
    mine = await service.check_placement(late, KARI, Actor(None, volunteer_id=KARI))
    assert OverlappingShiftError in [type(r) for r in mine.refusals]
    # A leader may still place her there.
    theirs = await service.check_placement(late, KARI, ADMIN)
    assert OverlappingShiftError not in [type(r) for r in theirs.refusals]


async def test_an_absent_holder_is_replaced_when_someone_takes_the_place(session) -> None:
    service = _service()
    await _setup_stjernesalen(service)
    places = await _places(service)
    kari = await service.place_volunteer(places["skjenker1"], KARI, ADMIN)
    await service.report_absence(
        kari.placement.placement_id, Actor(uuid4(), volunteer_id=KARI), "Syk"
    )

    await service.place_volunteer(places["skjenker1"], OLA, ADMIN)

    week = await service.get_week(STJERNESALEN, WEEK, ADMIN)
    assert [p.name for p in week.shifts[0].places[1].placements] == ["Ola N"]


async def test_a_gruppeadmin_of_skjenke_leads_the_bars_but_not_the_other_way(session) -> None:
    service = _service()
    await _setup_stjernesalen(service)
    skjenke_leader = Actor(auth_user_id=uuid4())
    bar_leader = Actor(auth_user_id=uuid4())
    await session.execute(
        text("""
            INSERT INTO public.group_admin_memberships (auth_user_id, group_id, created_at)
            VALUES (:skjenke, 1, now()), (:bar, 3, now())
        """),
        {"skjenke": skjenke_leader.auth_user_id, "bar": bar_leader.auth_user_id},
    )

    assert [g.name for g in await service.list_manageable_groups(skjenke_leader)] == [
        "Stjernesalen"
    ]
    with pytest.raises(NotPermittedError):
        await service.get_week(STJERNESALEN, WEEK, bar_leader)


async def test_a_shift_keeps_at_least_two_places(session) -> None:
    service = _service()
    await _setup_stjernesalen(service)
    places = await _places(service)

    await service.remove_place(places["skjenker2"], ADMIN)

    with pytest.raises(InvalidInputError):
        await service.remove_place(places["skjenker1"], ADMIN)


async def test_copy_week_copies_who_works_where(session) -> None:
    service = _service()
    await _setup_stjernesalen(service)
    places = await _places(service)
    await service.place_volunteer(places["skiftleder"], EVEN, ADMIN)
    await service.place_volunteer(places["skjenker1"], KARI, ADMIN)

    copied = await service.copy_week(STJERNESALEN, WEEK, date(2027, 1, 18), ADMIN)

    names = [p.placements[0].name for p in copied.shifts[0].places if p.placements]
    assert names == ["Even M", "Kari B"]


async def test_only_a_leader_of_the_volunteers_own_bar_agrees_a_week_off(session) -> None:
    service = _service()
    await _setup_stjernesalen(service)
    skjenke_leader = Actor(auth_user_id=uuid4())
    grondahls_leader = Actor(auth_user_id=uuid4())
    await session.execute(
        text("""
            INSERT INTO public.group_admin_memberships (auth_user_id, group_id, created_at)
            VALUES (:skjenke, 1, now()), (:grondahls, 3, now())
        """),
        {"skjenke": skjenke_leader.auth_user_id, "grondahls": grondahls_leader.auth_user_id},
    )

    # Kari is in Stjernesalen: a Grøndahls leader may place her, but not give her the week off.
    with pytest.raises(NotPermittedError):
        await service.set_week_off(KARI, WEEK, True, grondahls_leader)
    await service.set_week_off(KARI, WEEK, True, skjenke_leader)

    pool = await service.get_pool(STJERNESALEN, WEEK, ADMIN)
    assert next(m for m in pool if m.volunteer_id == KARI).week_off is True


async def _leader_of(session, group_id: int) -> Actor:
    leader = Actor(auth_user_id=uuid4())
    await session.execute(
        text("INSERT INTO public.group_admin_memberships (group_id, auth_user_id, created_at) VALUES (:g, :u, now())"),
        {"g": group_id, "u": leader.auth_user_id},
    )
    return leader


async def test_only_someone_who_leads_a_group_may_use_it_as_a_pool(session) -> None:
    service = _service()
    bar_leader = await _leader_of(session, GRONDAHLS)
    skjenke_leader = await _leader_of(session, SKJENKE)

    with pytest.raises(NotPermittedError):
        await service.save_group_settings(GroupSettings(GRONDAHLS, True, SKJENKE), bar_leader)
    assert (await service.get_group_settings(GRONDAHLS, bar_leader)).enabled is False

    # Their own group is theirs to use, and whoever leads the group above may choose that one.
    await service.save_group_settings(GroupSettings(GRONDAHLS, True, GRONDAHLS), bar_leader)
    await service.save_group_settings(GroupSettings(GRONDAHLS, True, SKJENKE), skjenke_leader)
    assert (await service.get_group_settings(GRONDAHLS, bar_leader)).pool_group_id == SKJENKE


async def test_a_bars_leader_saves_other_settings_and_keeps_the_pool(session) -> None:
    service = _service()
    await _setup_stjernesalen(service)
    bar_leader = await _leader_of(session, STJERNESALEN)

    await service.save_group_settings(GroupSettings(STJERNESALEN, True, SKJENKE, 5), bar_leader)
    saved = await service.get_group_settings(STJERNESALEN, bar_leader)
    assert (saved.pool_group_id, saved.training_shifts_needed) == (SKJENKE, 5)

    # Once changed to their own group, the wider pool is not theirs to take back.
    await service.save_group_settings(GroupSettings(STJERNESALEN, True, None, 5), bar_leader)
    with pytest.raises(NotPermittedError):
        await service.save_group_settings(GroupSettings(STJERNESALEN, True, SKJENKE, 5), bar_leader)


async def test_a_group_that_does_not_use_skiftlista_has_no_pool(session) -> None:
    service = _service()
    with pytest.raises(GroupNotEnabledError):
        await service.get_pool(GRONDAHLS, WEEK, ADMIN)


async def test_a_leader_of_another_group_is_refused_before_learning_if_a_group_exists(
    session,
) -> None:
    service = _service()
    stranger = Actor(auth_user_id=uuid4())

    with pytest.raises(NotPermittedError):
        await service.get_week(999, WEEK, stranger)


async def test_the_board_shows_someone_who_lost_their_qualification_in_red(session) -> None:
    service = _service()
    await _setup_stjernesalen(service)
    places = await _places(service)
    await service.place_volunteer(places["skjenker1"], KARI, ADMIN)
    await session.execute(text(
        "DELETE FROM public.volunteer_qualifications WHERE volunteer_id = 10"
    ))

    week = await service.get_week(STJERNESALEN, WEEK, ADMIN)

    kari = week.shifts[0].places[1].placements[0]
    # She stays placed, with the same red warning as if a leader had confirmed it.
    assert kari.warnings == [NotQualifiedWarning(places["skjenker1"], KARI, "skjenker")]


async def test_the_board_counts_answers_and_who_has_not_answered(session) -> None:
    service = _service()
    await _setup_stjernesalen(service)
    places = await _places(service)
    await service.set_wishes(KARI, [(places["shift"], WishAnswer.WANT)], Actor(uuid4(), volunteer_id=KARI))
    await service.set_week_off(EVEN, WEEK, True, ADMIN)

    counts = (await service.get_week(STJERNESALEN, WEEK, ADMIN)).shifts[0].wish_counts

    # Pool: Kari, Even, Sara (Stjernesalen) and Ola (Grøndahls).
    assert (counts.want, counts.can, counts.cannot, counts.unanswered) == (1, 0, 1, 2)


async def test_the_pool_shows_hours_busy_days_answers_and_training(session) -> None:
    service = _service()
    await _setup_stjernesalen(service)
    places = await _places(service)
    sara = await service.place_volunteer(places["skjenker1"], SARA, ADMIN, override=True)
    await service.set_placement_times(sara.placement.placement_id, None, at(15, 23), ADMIN)
    await service.set_wishes(SARA, [(places["shift"], WishAnswer.WANT)], Actor(uuid4(), volunteer_id=SARA))
    # Sara has been in training since before the shift; the shift is over a week later.
    await session.execute(text(
        "UPDATE public.volunteer_qualifications SET created_at = '2027-01-01' WHERE volunteer_id = 13"
    ))
    later = ShiftsService(ShiftsRepository(), clock=lambda: at(20, 12))

    pool = await later.get_pool(STJERNESALEN, WEEK, ADMIN)

    member = next(m for m in pool if m.volunteer_id == SARA)
    assert member.minutes_this_week == 180
    assert member.busy_days == [FRIDAY]
    assert member.answer_status.value == "done"
    assert [(t.place_kind, t.done, t.required, t.ready) for t in member.training] == [
        (PlaceKind.SKJENKER, 1, 3, False)
    ]


async def test_two_leaders_cannot_overwrite_each_other_unknowingly(session) -> None:
    service = _service()
    await _setup_stjernesalen(service)
    places = await _places(service)
    read = await service.get_week(STJERNESALEN, WEEK, ADMIN)

    await service.place_volunteer(
        places["skiftleder"], EVEN, ADMIN, expected_version=read.version
    )

    # The other leader still has the old copy of the week.
    with pytest.raises(WeekChangedError):
        await service.place_volunteer(
            places["skjenker1"], KARI, ADMIN, expected_version=read.version
        )


async def test_changing_a_published_week_is_marked_until_it_is_published_again(session) -> None:
    service = _service()
    await _setup_stjernesalen(service)
    places = await _places(service)
    await service.publish_week(STJERNESALEN, WEEK, ADMIN)

    await service.place_volunteer(places["skjenker1"], KARI, ADMIN)

    week = await service.get_week(STJERNESALEN, WEEK, ADMIN)
    assert week.changed_after_publish_by == ADMIN.auth_user_id
    strip = await service.list_week_states(STJERNESALEN, WEEK, date(2027, 1, 18), ADMIN)
    assert [(s.state, s.changed_after_publish) for s in strip] == [
        (WeekState.PUBLISHED, True),
        (WeekState.DRAFT, False),
    ]
    await service.publish_week(STJERNESALEN, WEEK, ADMIN)
    assert (await service.get_week(STJERNESALEN, WEEK, ADMIN)).changed_after_publish_at is None


async def test_planning_ahead_a_verv_this_semester_counts_for_the_next(session) -> None:
    """In December the spring verv are often not registered yet: an autumn verv still counts for
    January, until January comes."""
    nora = 14
    await session.execute(text("""
        INSERT INTO public.volunteer_records (id, first_name, last_name, gender, birth_date, created_at)
        VALUES (14, 'Nora', 'A', 'U', '2000-01-01', now())
    """))
    await session.execute(text("""
        INSERT INTO public.role_assignments (volunteer_id, group_id, role_id, semester, contract_signed)
        VALUES (14, 2, 1, 20262, true)
    """))
    await session.execute(text("""
        INSERT INTO public.volunteer_qualifications (volunteer_id, group_id, place_kind, status)
        VALUES (14, 1, 'skjenker', 'approved')
    """))
    await session.execute(text(
        "INSERT INTO public.course_completions (volunteer_id, course_id, completed_semester) "
        "VALUES (14, 1, 20262)"
    ))
    december = ShiftsService(
        ShiftsRepository(), clock=lambda: datetime(2026, 12, 14, 12, 0, tzinfo=OSLO)
    )
    await _setup_stjernesalen(december)
    places = await _places(december)
    actor = Actor(auth_user_id=uuid4(), volunteer_id=nora)

    wishes = await december.list_wishes(nora, date(2027, 1, 1), actor)
    assert places["shift"] in {w.shift_id for w in wishes}
    pool = await december.get_pool(STJERNESALEN, WEEK, ADMIN)
    assert nora in {m.volunteer_id for m in pool}
    checked = await december.check_placement(places["skjenker1"], nora, ADMIN)
    assert checked.refusals == []

    january = _service()
    assert await january.list_wishes(nora, date(2027, 1, 1), actor) == []
    assert nora not in {m.volunteer_id for m in await january.get_pool(STJERNESALEN, WEEK, ADMIN)}


async def test_free_places_without_an_end_reach_every_published_week(session) -> None:
    service = _service()
    await _setup_stjernesalen(service)
    spring = date(2027, 4, 12)
    await service.generate_shifts(STJERNESALEN, spring, date(2027, 4, 18), ADMIN)
    await service.publish_week(STJERNESALEN, WEEK, ADMIN)
    await service.publish_week(STJERNESALEN, spring, ADMIN)
    kari = Actor(auth_user_id=uuid4(), volunteer_id=KARI)

    free = await service.list_free_places(KARI, WEEK, None, kari)

    # The week of 18 January is not published, so it has no free places.
    assert sorted({row.starts_at.date() for row in free}) == [FRIDAY, date(2027, 4, 16)]


async def test_free_places_load_nothing_for_weeks_that_are_not_published(session, monkeypatch) -> None:
    """Shifts are made for a whole semester ahead, and few of the weeks are published."""
    service = _service()
    await _setup_stjernesalen(service)
    await service.publish_week(STJERNESALEN, WEEK, ADMIN)
    places = await _places(service)
    loaded: list[list[int]] = []
    places_of = service.repository.places

    async def record(shift_ids):
        loaded.append(list(shift_ids))
        return await places_of(shift_ids)

    monkeypatch.setattr(service.repository, "places", record)
    kari = Actor(auth_user_id=uuid4(), volunteer_id=KARI)

    free = await service.list_free_places(KARI, WEEK, None, kari)

    assert {row.shift_id for row in free} == {places["shift"]}
    assert loaded == [[places["shift"]]]


async def test_each_week_counts_requests_from_its_own_publishing(session) -> None:
    service = _service()
    await _setup_stjernesalen(service)
    next_week = date(2027, 1, 18)
    first = (await service.get_week(STJERNESALEN, WEEK, ADMIN)).shifts[0].shift_id
    second = (await service.get_week(STJERNESALEN, next_week, ADMIN)).shifts[0].shift_id
    kari = Actor(auth_user_id=uuid4(), volunteer_id=KARI)

    async def requested() -> set[int]:
        free = await service.list_free_places(KARI, WEEK, None, kari)
        return {row.shift_id for row in free if row.requested}

    async def on_the_board(week: date) -> list[int]:
        return (await service.get_week(STJERNESALEN, week, ADMIN)).shifts[0].requested_by

    # One answer for both shifts, while only the first week is published.
    await service.publish_week(STJERNESALEN, WEEK, ADMIN)
    want = [(first, WishAnswer.WANT), (second, WishAnswer.WANT)]
    await service.set_wishes(KARI, want, kari)
    await service.publish_week(STJERNESALEN, next_week, ADMIN)
    assert await requested() == {first}
    assert (await on_the_board(WEEK), await on_the_board(next_week)) == ([KARI], [])

    # Back to draft and published again: the answer is kept, as a wish from the planning.
    await service.unpublish_week(STJERNESALEN, WEEK, ADMIN)
    await service.publish_week(STJERNESALEN, WEEK, ADMIN)
    assert await requested() == set()
    assert await on_the_board(WEEK) == []


async def _absent(service: ShiftsService, place_id: int, volunteer_id: int) -> int:
    """Someone placed by a leader who has reported absence. Returns the placement."""
    placed = await service.place_volunteer(place_id, volunteer_id, ADMIN)
    placement_id = placed.placement.placement_id
    await service.report_absence(placement_id, Actor(uuid4(), volunteer_id=volunteer_id))
    return placement_id


async def _on_place(service: ShiftsService, place_id: int, week: date = WEEK) -> list[int]:
    board = await service.get_week(STJERNESALEN, week, ADMIN)
    return [
        p.volunteer_id
        for shift in board.shifts
        for place in shift.places
        if place.place_id == place_id
        for p in place.placements
    ]


async def test_moving_someone_to_an_absent_persons_place_removes_the_absent_one(session) -> None:
    service = _service()
    await _setup_stjernesalen(service)
    places = await _places(service)
    await _absent(service, places["skjenker1"], KARI)
    ola = await service.place_volunteer(places["skjenker2"], OLA, ADMIN)

    await service.move_placement(ola.placement.placement_id, places["skjenker1"], ADMIN)

    assert await _on_place(service, places["skjenker1"]) == [OLA]


async def test_a_swap_removes_the_absent_ones_on_both_places(session) -> None:
    service = _service()
    await _setup_stjernesalen(service)
    first = await _places(service)
    next_week = date(2027, 1, 18)
    second = (await service.get_week(STJERNESALEN, next_week, ADMIN)).shifts[0].places[1].place_id
    repository = ShiftsRepository()
    ola = await service.place_volunteer(first["skjenker1"], OLA, ADMIN)
    await service.place_volunteer(second, EVEN, ADMIN, override=True)
    # Absent people left on both places.
    for place_id, volunteer_id in ((first["skjenker1"], KARI), (second, SARA)):
        placement_id = await repository.insert_placement(place_id, volunteer_id, None)
        await repository.update_placement(placement_id, absent=True)

    await service.move_placement(
        ola.placement.placement_id, second, ADMIN, exchange=True, override=True
    )

    assert await _on_place(service, second, next_week) == [OLA]
    assert await _on_place(service, first["skjenker1"]) == [EVEN]


async def test_moving_an_absent_person_takes_nobodys_place(session) -> None:
    service = _service()
    await _setup_stjernesalen(service)
    places = await _places(service)
    await _absent(service, places["skjenker1"], KARI)
    ola = await _absent(service, places["skjenker2"], OLA)

    await service.move_placement(ola, places["skjenker1"], ADMIN)

    assert sorted(await _on_place(service, places["skjenker1"])) == [KARI, OLA]


async def test_copying_a_week_replaces_an_absent_person(session) -> None:
    service = _service()
    await _setup_stjernesalen(service)
    places = await _places(service)
    next_week = date(2027, 1, 18)
    target = (await service.get_week(STJERNESALEN, next_week, ADMIN)).shifts[0].places[1].place_id
    await service.place_volunteer(places["skjenker1"], OLA, ADMIN)
    await _absent(service, target, KARI)

    await service.copy_week(STJERNESALEN, WEEK, next_week, ADMIN)

    assert await _on_place(service, target, next_week) == [OLA]


async def test_absence_is_not_withdrawn_once_someone_has_the_place(session) -> None:
    service = _service()
    await _setup_stjernesalen(service)
    places = await _places(service)
    friday = (await service.get_week(STJERNESALEN, WEEK, ADMIN)).shifts[0]
    kari = Actor(uuid4(), volunteer_id=KARI)
    early = await service.place_volunteer(places["skjenker1"], KARI, ADMIN)
    await service.set_placement_times(
        early.placement.placement_id, friday.starts_at, at(15, 23), ADMIN
    )
    await service.report_absence(early.placement.placement_id, kari)
    # Ola has the rest of the evening, then also Kari's part.
    ola = await ShiftsRepository().insert_placement(places["skjenker1"], OLA, None)
    await service.set_placement_times(ola, at(15, 23), friday.ends_at, ADMIN)
    await service.withdraw_absence(early.placement.placement_id, kari)
    await service.report_absence(early.placement.placement_id, kari)
    await service.set_placement_times(ola, None, None, ADMIN)

    with pytest.raises(PlaceTakenError):
        await service.withdraw_absence(early.placement.placement_id, kari)


@pytest.mark.parametrize("published", [True, False])
async def test_absence_is_not_withdrawn_while_on_another_shift(session, published) -> None:
    service = _service()
    await _setup_stjernesalen(service)
    await service.save_group_settings(GroupSettings(GRONDAHLS, True, SKJENKE), ADMIN)
    await service.save_template(
        Template(None, GRONDAHLS, 1, "Kveld", 4, time(20), time(2), True,
                 [PlaceKind.SKIFTLEDER, PlaceKind.SKJENKER]),
        ADMIN,
    )
    await service.generate_shifts(GRONDAHLS, WEEK, FRIDAY, ADMIN)
    other = (await service.get_week(GRONDAHLS, WEEK, ADMIN)).shifts[0]
    if published:
        await service.publish_week(GRONDAHLS, WEEK, ADMIN)
    placement_id = await _absent(service, (await _places(service))["skjenker1"], KARI)
    await service.approve_simultaneous_work(
        STJERNESALEN, await _approval_target(service, other.places[1].place_id), KARI, ADMIN
    )
    moved = await service.place_volunteer(other.places[1].place_id, KARI, ADMIN)
    kari = Actor(uuid4(), volunteer_id=KARI)

    with pytest.raises(OverlappingShiftError) as refused:
        await service.withdraw_absence(placement_id, kari)
    assert refused.value.shift_id == other.shift_id
    # The app explains a shift Kari can't see yet.
    assert refused.value.unpublished is not published
    with pytest.raises(OverlappingShiftError):
        await service.withdraw_absence(placement_id, ADMIN)

    await service.remove_placement(moved.placement.placement_id, ADMIN)
    assert (await service.withdraw_absence(placement_id, kari)).absent is False


async def test_absence_is_withdrawn_even_if_a_course_is_missing_now(session) -> None:
    service = _service()
    await _setup_stjernesalen(service)
    placement_id = await _absent(service, (await _places(service))["skjenker1"], KARI)
    await session.execute(text("DELETE FROM public.course_completions"))

    kari = Actor(uuid4(), volunteer_id=KARI)
    assert (await service.withdraw_absence(placement_id, kari)).absent is False


async def _asked(service: ShiftsService, volunteer_id: int) -> tuple[list[int], bool]:
    """Who the board shows as asking for the shift, and what the volunteer's own app says."""
    board = (await service.get_week(STJERNESALEN, WEEK, ADMIN)).shifts[0].requested_by
    free = await service.list_free_places(
        volunteer_id, WEEK, date(2027, 1, 17), Actor(uuid4(), volunteer_id=volunteer_id)
    )
    return board, any(row.requested for row in free)


async def test_taking_a_place_is_not_asking_for_the_shift(session) -> None:
    service = _service()
    await _setup_stjernesalen(service)
    places = await _places(service)
    kari = Actor(uuid4(), volunteer_id=KARI)
    await service.set_wishes(KARI, [(places["shift"], WishAnswer.CANNOT)], kari)
    await service.publish_week(STJERNESALEN, WEEK, ADMIN)
    taken = await service.place_volunteer(places["skjenker1"], KARI, kari)
    board = (await service.get_week(STJERNESALEN, WEEK, ADMIN)).shifts[0]

    await service.report_absence(taken.placement.placement_id, kari)
    assert await _asked(service, KARI) == ([], False)
    await service.withdraw_absence(taken.placement.placement_id, kari)
    await service.remove_placement(taken.placement.placement_id, ADMIN)
    assert await _asked(service, KARI) == ([], False)
    # The earlier "cannot" was replaced when Kari took the place.
    assert board.places[1].placements[0].wish is WishAnswer.CAN


async def test_someone_who_asked_and_was_removed_still_asks_but_not_after_absence(session) -> None:
    service = _service()
    await _setup_stjernesalen(service)
    places = await _places(service)
    await service.publish_week(STJERNESALEN, WEEK, ADMIN)
    kari = Actor(uuid4(), volunteer_id=KARI)
    await service.set_wishes(KARI, [(places["shift"], WishAnswer.WANT)], kari)

    placed = await service.place_volunteer(places["skjenker1"], KARI, ADMIN)
    await service.remove_placement(placed.placement.placement_id, ADMIN)
    assert await _asked(service, KARI) == ([KARI], True)

    # Asked, then took the place: still their own request.
    taken = await service.place_volunteer(places["skjenker1"], KARI, kari)
    await service.remove_placement(taken.placement.placement_id, ADMIN)
    assert await _asked(service, KARI) == ([KARI], True)

    # Reporting absence answers it: they can't after all, also once someone has the place.
    await _absent(service, places["skjenker1"], KARI)
    assert await _asked(service, KARI) == ([], False)
    await service.place_volunteer(places["skjenker1"], OLA, ADMIN)
    assert await _asked(service, KARI) == ([], False)


async def test_a_cancelled_shift_has_no_warnings_and_needs_no_answer(session) -> None:
    service = _service()
    await _setup_stjernesalen(service)
    places = await _places(service)
    # Two shifts that week: Friday's, and one the day before that is cancelled.
    cancelled = await session.scalar(text("""
        INSERT INTO public.shifts (group_id, venue_id, title, starts_at, ends_at)
        VALUES (2, 1, 'Ekstra', '2027-01-14 20:00+01', '2027-01-15 02:00+01') RETURNING id
    """))
    place = await session.scalar(text(
        "INSERT INTO public.shift_places (shift_id, place_kind, position) "
        "VALUES (:shift, 'skiftleder', 0) RETURNING id"
    ), {"shift": cancelled})
    # Not qualified: red on a shift that is on.
    await service.place_volunteer(place, KARI, ADMIN, override=True)
    await service.publish_week(STJERNESALEN, WEEK, ADMIN)
    await session.execute(text(
        "INSERT INTO public.shift_wishes (volunteer_id, shift_id, answer) VALUES (12, :shift, 'can')"
    ), {"shift": places["shift"]})

    async def board():
        week = await service.get_week(STJERNESALEN, WEEK, ADMIN)
        shift = next(s for s in week.shifts if s.shift_id == cancelled)
        pool = await service.get_pool(STJERNESALEN, WEEK, ADMIN)
        even = next(m for m in pool if m.volunteer_id == EVEN)
        return shift.warnings + shift.places[0].placements[0].warnings, even.answer_status.value

    warnings, answered = await board()
    assert warnings and answered == "started"

    await service.cancel_shift(cancelled, ADMIN)

    assert await board() == ([], "done")


async def test_absence_a_leader_reports_marks_a_published_week_as_changed(session) -> None:
    service = _service()
    await _setup_stjernesalen(service)
    places = await _places(service)
    placed = await service.place_volunteer(places["skjenker1"], KARI, ADMIN)
    placement_id = placed.placement.placement_id
    await service.publish_week(STJERNESALEN, WEEK, ADMIN)
    kari = Actor(auth_user_id=uuid4(), volunteer_id=KARI)

    async def changed() -> bool:
        week = await service.get_week(STJERNESALEN, WEEK, ADMIN)
        return week.changed_after_publish_at is not None

    await service.report_absence(placement_id, kari)
    await service.withdraw_absence(placement_id, kari)
    assert not await changed()

    await service.report_absence(placement_id, ADMIN)
    assert await changed()


NEXT_WEEK = date(2027, 1, 18)


async def _next(service: ShiftsService):
    return (await service.get_week(STJERNESALEN, NEXT_WEEK, ADMIN)).shifts[0]


def _who(shift) -> list[tuple[str, list[str]]]:
    return [(p.place_kind.value, [x.name for x in p.placements]) for p in shift.places]


async def test_copying_finds_a_free_place_when_the_places_do_not_line_up(session) -> None:
    service = _service()
    await _setup_stjernesalen(service)
    places = await _places(service)
    await service.place_volunteer(places["skjenker1"], KARI, ADMIN)
    await service.place_volunteer(places["skjenker2"], OLA, ADMIN)
    # Someone already has the first skjenker place next week, and the leader added one.
    target = await _next(service)
    await service.place_volunteer(target.places[1].place_id, SARA, ADMIN, override=True)
    await service.add_place(places["shift"], PlaceKind.SKJENKER, ADMIN)

    await service.copy_week(STJERNESALEN, WEEK, NEXT_WEEK, ADMIN)

    assert _who(await _next(service)) == [
        ("skiftleder", []), ("skjenker", ["Sara H"]), ("skjenker", ["Kari B"]),
        ("skjenker", ["Ola N"]),
    ]


async def test_copying_keeps_when_people_arrive_and_leave(session) -> None:
    service = _service()
    await _setup_stjernesalen(service)
    places = await _places(service)
    # Two people share the place, one after the other.
    for volunteer, arrives, leaves in ((KARI, None, at(15, 23)), (OLA, at(15, 23), at(16, 1))):
        placed = await service.place_volunteer(places["skjenker1"], volunteer, ADMIN) if (
            volunteer == KARI
        ) else await service.place_volunteer(places["skjenker2"], volunteer, ADMIN)
        await service.set_placement_times(placed.placement.placement_id, arrives, leaves, ADMIN)
    await session.execute(text(
        "UPDATE public.shift_placements SET place_id = :place WHERE volunteer_id = :ola"
    ), {"place": places["skjenker1"], "ola": OLA})

    await service.copy_week(STJERNESALEN, WEEK, NEXT_WEEK, ADMIN)

    shared = (await _next(service)).places[1].placements
    assert [(p.name, p.arrives_at, p.leaves_at) for p in shared] == [
        ("Kari B", None, at(22, 23)), ("Ola N", at(22, 23), at(23, 1)),
    ]


async def test_copied_times_follow_the_clock_and_the_new_hours() -> None:
    def shift(day, start, end):
        return {
            "starts_at": datetime(2027, 3, day, start, tzinfo=OSLO),
            "ends_at": datetime(2027, 3, day + (end < start), end, tzinfo=OSLO),
        }

    def moment(day, hour):
        return datetime(2027, 3, day, hour, tzinfo=OSLO)

    friday, after_clock_change = shift(26, 20, 3), shift(29, 20, 3)
    late = {"arrives_at": moment(26, 21), "leaves_at": None}
    # 21:00 in winter time is 21:00 in summer time too.
    assert _copied_times(late, friday, after_clock_change) == (moment(29, 21), None)
    # The new shift starts later, or ends before they would come.
    assert _copied_times(late, friday, shift(29, 22, 3)) == (None, None)
    assert _copied_times(late, friday, shift(29, 12, 18)) == (None, None)


async def test_copying_keeps_the_number_of_places(session) -> None:
    service = _service()
    await _setup_stjernesalen(service)
    places = await _places(service)
    await service.add_place(places["shift"], PlaceKind.SKJENKER, ADMIN)
    await service.place_volunteer(places["skjenker1"], KARI, ADMIN)

    await service.copy_week(STJERNESALEN, WEEK, NEXT_WEEK, ADMIN)
    assert [kind for kind, _ in _who(await _next(service))] == ["skiftleder"] + ["skjenker"] * 3

    # Fewer again: only places nobody is on go, and Ola keeps the one they have.
    free = [p for p in (await _first(service)).places if not p.placements]
    for place in [p for p in free if p.place_kind is PlaceKind.SKJENKER]:
        await service.remove_place(place.place_id, ADMIN)
    assert len((await _first(service)).places) == 2
    last = (await _next(service)).places[3].place_id
    await service.place_volunteer(last, OLA, ADMIN)

    await service.copy_week(STJERNESALEN, WEEK, NEXT_WEEK, ADMIN)

    assert _who(await _next(service)) == [
        ("skiftleder", []), ("skjenker", ["Kari B"]), ("skjenker", ["Ola N"]),
    ]


async def _first(service: ShiftsService):
    return (await service.get_week(STJERNESALEN, WEEK, ADMIN)).shifts[0]


async def test_in_december_a_spring_verv_shows_januarys_free_places(session) -> None:
    # Kari's verv is for spring 2027 only.
    december = ShiftsService(
        ShiftsRepository(), clock=lambda: datetime(2026, 12, 14, 12, 0, tzinfo=OSLO)
    )
    await _setup_stjernesalen(december)
    await december.generate_shifts(STJERNESALEN, date(2026, 12, 18), date(2026, 12, 18), ADMIN)
    await december.publish_week(STJERNESALEN, date(2026, 12, 18), ADMIN)
    await december.publish_week(STJERNESALEN, WEEK, ADMIN)
    places = await _places(december)
    kari = Actor(auth_user_id=uuid4(), volunteer_id=KARI)

    assert [g.group_id for g in await december.get_volunteer_access(KARI, kari)] == [STJERNESALEN]
    free = await december.list_free_places(KARI, date(2026, 12, 14), None, kari)

    # Not December's shift: the verv doesn't count yet then.
    assert {f.starts_at.date() for f in free} == {FRIDAY}
    assert next(f for f in free if f.place_kind is PlaceKind.SKJENKER).action == "take"
    await december.place_volunteer(places["skjenker1"], KARI, kari)


async def test_an_autumn_verv_shows_free_places_this_semester_and_the_next(session) -> None:
    await session.execute(text(
        "UPDATE public.role_assignments SET semester = 20262 WHERE volunteer_id = 10"
    ))
    kari = Actor(auth_user_id=uuid4(), volunteer_id=KARI)

    async def days(now: datetime) -> set[date]:
        service = ShiftsService(ShiftsRepository(), clock=lambda: now)
        free = await service.list_free_places(KARI, now.date(), None, kari)
        return {f.starts_at.date() for f in free}

    december = datetime(2026, 12, 14, 12, 0, tzinfo=OSLO)
    service = ShiftsService(ShiftsRepository(), clock=lambda: december)
    await _setup_stjernesalen(service)
    await service.generate_shifts(STJERNESALEN, date(2026, 12, 18), date(2026, 12, 18), ADMIN)
    await service.publish_week(STJERNESALEN, date(2026, 12, 18), ADMIN)
    await service.publish_week(STJERNESALEN, WEEK, ADMIN)

    assert await days(december) == {date(2026, 12, 18), FRIDAY}
    # In January it no longer counts.
    assert await days(NOW) == set()


async def test_the_pool_says_what_is_approved_in_a_group_above(session) -> None:
    service = _service()
    await _setup_stjernesalen(service)
    await session.execute(text("DELETE FROM public.volunteer_qualifications"))
    # Kari is approved above, Ola here, Even in both, Sara is only in training above.
    await session.execute(text("""
        INSERT INTO public.volunteer_qualifications (volunteer_id, group_id, place_kind, status)
        VALUES (10, 1, 'skjenker', 'approved'), (11, 2, 'skjenker', 'approved'),
               (12, 1, 'skjenker', 'approved'), (12, 2, 'skjenker', 'approved'),
               (13, 1, 'skjenker', 'in_training')
    """))

    pool = await service.get_pool(STJERNESALEN, WEEK, ADMIN)

    above = {m.volunteer_id: m.approved_above for m in pool}
    assert above[KARI] == above[EVEN] == [PlaceKind.SKJENKER]
    assert above[OLA] == above[SARA] == []


async def test_pause_preserves_history_and_stops_registration_and_block(session):
    from app.domain.courses.repository import CoursesRepository
    from app.domain.courses.service import CoursesService, InvalidCourseCompletionError

    kurs = CoursesService(CoursesRepository())
    service = _service()
    await _setup_stjernesalen(service)
    await kurs.set_active(BRANNKURS, False)
    assert len((await kurs.get_course_detail(BRANNKURS)).recent_completions) == 3
    with pytest.raises(InvalidCourseCompletionError):
        await kurs.create_course_completions(
            course_id=1, volunteer_ids=[SARA], year=2027, term=1
        )
    assert not await kurs.list_courses()
    await service.place_volunteer((await _places(service))["skjenker1"], SARA, ADMIN)
    await kurs.set_active(BRANNKURS, True)
    assert len(await kurs.list_courses()) == 1


async def test_invalid_requirement_mode_identifies_course_and_group(session):
    from app.domain.courses.repository import CoursesRepository
    from app.domain.courses.service import CoursesService

    courses = CoursesService(CoursesRepository())
    with pytest.raises(InvalidCourseRequirementModeError) as caught:
        await courses.set_requirement(1, STJERNESALEN, "invalid", manager=None, admin=True)

    assert caught.value.course_id == 1
    assert caught.value.group_id == STJERNESALEN
    assert caught.value.mode == "invalid"


async def test_inherited_requirement_can_be_waived_only_in_scope(session):
    from app.domain.courses.repository import CoursesRepository
    from app.domain.courses.service import CoursesService

    kurs = CoursesService(CoursesRepository())
    leader = uuid4()
    await session.execute(
        text(
            "INSERT INTO public.group_admin_memberships (auth_user_id,group_id,created_at) VALUES (:id,2,now())"
        ),
        {"id": leader},
    )
    for target in (SKJENKE, GRONDAHLS):
        with pytest.raises(CourseRequirementAccessDeniedError) as caught:
            await kurs.set_requirement(1, target, "off", manager=leader)
        assert caught.value.course_id == 1
        assert caught.value.group_id == target
    service = _service()
    await _setup_stjernesalen(service)
    await kurs.set_requirement(1, STJERNESALEN, "off", manager=leader)
    place = (await _places(service))["skjenker1"]
    pool = {
        v.volunteer_id: v for v in await service.get_pool(STJERNESALEN, WEEK, ADMIN)
    }
    assert not pool[SARA].missing_courses
    await kurs.set_requirement(1, STJERNESALEN, "inherit", manager=leader)
    with pytest.raises(ConfirmationRequiredError):
        await service.place_volunteer(place, SARA, ADMIN)


async def test_suggestions_respect_inherited_courses_and_local_exemptions(session) -> None:
    from app.domain.courses.repository import CoursesRepository
    from app.domain.courses.service import CoursesService

    service = _service()
    courses = CoursesService(CoursesRepository())
    await _setup_stjernesalen(service)
    await _setup_grondahls(service)
    for group, volunteer in [(STJERNESALEN, KARI), (GRONDAHLS, OLA)]:
        shift = (await service.get_week(group, WEEK, ADMIN)).shifts[0]
        actor = Actor(uuid4(), volunteer_id=volunteer)
        await service.set_wishes(volunteer, [(shift.shift_id, WishAnswer.WANT)], actor)

    async def suggested(group: int) -> list[int]:
        suggestions = await service.suggest_placements(group, WEEK, ADMIN)
        week = await service.get_week(group, WEEK, ADMIN)
        assert all(not place.placements for shift in week.shifts for place in shift.places)
        return [s.volunteer_id for s in suggestions]

    assert await suggested(STJERNESALEN) == [KARI]
    assert await suggested(GRONDAHLS) == [OLA]

    await session.execute(
        text("INSERT INTO public.courses (id, name) VALUES (2, 'HMS'), (3, 'Digital')")
    )
    await courses.set_requirement(2, SKJENKE, "on", manager=None, admin=True)
    assert await suggested(STJERNESALEN) == []
    await courses.set_requirement(2, STJERNESALEN, "off", manager=None, admin=True)
    assert await suggested(STJERNESALEN) == [KARI]
    assert await suggested(GRONDAHLS) == []
    await courses.set_requirement(2, STJERNESALEN, "inherit", manager=None, admin=True)
    assert await suggested(STJERNESALEN) == []

    # For spring 2027, spring 2025 has expired and autumn 2025 still counts.
    await courses.set_equivalence(2, 3, True)

    async def complete_both(term: int) -> None:
        await courses.create_course_completion(course_id=2, volunteer_id=OLA, year=2025, term=term)
        await courses.create_course_completion(course_id=3, volunteer_id=KARI, year=2025, term=term)

    await complete_both(1)
    assert await suggested(GRONDAHLS) == []
    assert await suggested(STJERNESALEN) == []
    await complete_both(2)
    assert await suggested(GRONDAHLS) == [OLA]
    assert await suggested(STJERNESALEN) == [KARI]

    await courses.set_equivalence(2, 3, False)
    assert await suggested(STJERNESALEN) == []


async def test_equivalent_courses_satisfy_both_requirements_without_copying(
    session,
):
    from app.domain.courses.repository import CoursesRepository
    from app.domain.courses.service import CoursesService

    kurs = CoursesService(CoursesRepository())
    await session.execute(
        text("INSERT INTO public.courses (id,name) VALUES (2,'Digital'),(3,'Other')")
    )
    await kurs.set_requirement(2, 1, "on", admin=True, manager=None)
    await kurs.create_course_completion(
        course_id=2, volunteer_id=SARA, year=2026, term=2
    )
    service = _service()
    await _setup_stjernesalen(service)
    await kurs.set_equivalence(2, 1, True)
    await kurs.set_equivalence(2, 3, True)
    pool = {
        v.volunteer_id: v for v in await service.get_pool(STJERNESALEN, WEEK, ADMIN)
    }
    assert not pool[KARI].missing_courses and not pool[SARA].missing_courses
    assert len((await kurs.get_course_detail(1)).recent_completions) == 3
    await kurs.set_requirement(3, 1, "on", admin=True, manager=None)
    pool = {
        v.volunteer_id: v for v in await service.get_pool(STJERNESALEN, WEEK, ADMIN)
    }
    assert [v.course_id for v in pool[KARI].missing_courses] == [3]
    await kurs.set_equivalence(1, 2, False)
    with pytest.raises(ConfirmationRequiredError):
        await service.place_volunteer(
            (await _places(service))["skjenker1"], SARA, ADMIN
        )


async def test_overview_counts_people_once_across_subgroups_and_semesters(
    session,
):
    from app.domain.courses.repository import CoursesRepository
    from app.domain.courses.service import CoursesService

    kurs = CoursesService(CoursesRepository())
    await session.execute(
        text(
            "INSERT INTO public.role_assignments (volunteer_id,group_id,role_id,semester,contract_signed) VALUES (10,3,2,20271,true)"
        )
    )
    await kurs.create_course_completion(
        course_id=1, volunteer_id=KARI, year=2027, term=1
    )
    overview = await kurs.overview(group_id=SKJENKE, semester=20271)
    assert overview.members == 4
    (course,) = overview.courses
    assert course.people == 3
    assert course.groups == ["Grøndahls", "Skjenkegruppen", "Stjernesalen"]
    await kurs.set_requirement(1, 2, "off", manager=None, admin=True)
    detail = await kurs.get_course_detail(1, admin=True)
    assert [g.group_name for g in detail.required_groups] == [
        "Grøndahls",
        "Skjenkegruppen",
    ]
    assert detail.exceptions[0].group_name == "Stjernesalen"


async def test_inactive_history_is_searchable_but_volunteer_registration_is_closed(
    session,
):
    from app.domain.courses.repository import CoursesRepository
    from app.domain.courses.service import CoursesService, CourseDeleteBlockedError
    from app.domain.role_assignments.repository import RoleAssignmentsRepository
    from app.domain.role_assignments.service import (
        RoleAssignmentsService,
        InvalidCourseCompletionError,
    )

    kurs = CoursesService(CoursesRepository())
    await kurs.set_active(1, False)
    assert [c.course_id for c in await kurs.list_courses(include_inactive=True)] == [1]
    with pytest.raises(CourseDeleteBlockedError):
        await kurs.delete_course(1)
    roles = RoleAssignmentsService(RoleAssignmentsRepository(), lambda _: None)
    with pytest.raises(InvalidCourseCompletionError):
        await roles.add_course_completion(
            volunteer_id=SARA, course_id=1, year=2027, term=1
        )


async def test_skonk_reads_effective_requirements_and_status(session):
    from app.domain.courses.repository import CoursesRepository
    from app.domain.courses.service import CoursesService

    kurs = CoursesService(CoursesRepository())

    async def required():
        return set(
            await session.scalars(
                text(
                    "SELECT group_id FROM agent.group_course_requirements WHERE course_id=1"
                )
            )
        )

    assert await required() == {SKJENKE, STJERNESALEN, GRONDAHLS}
    await kurs.set_requirement(1, STJERNESALEN, "off", manager=None, admin=True)
    assert await required() == {SKJENKE, GRONDAHLS}
    await kurs.set_active(1, False)
    assert not await required()
    assert (
        await session.scalar(text("SELECT is_active FROM agent.courses WHERE id=1"))
        is False
    )
    assert (
        await session.scalar(
            text("SELECT count(*) FROM agent.course_completions WHERE course_id=1")
        )
        == 3
    )
    await kurs.set_active(1, True)
    assert await required() == {SKJENKE, GRONDAHLS}


async def test_link_preview_covers_both_courses_exemptions_and_pauses(session):
    from app.domain.courses.repository import CoursesRepository
    from app.domain.courses.service import CoursesService

    kurs = CoursesService(CoursesRepository())
    await session.execute(
        text("INSERT INTO public.courses(id,name) VALUES(2,'Digital')")
    )
    await session.execute(
        text(
            "INSERT INTO public.groups(id,slug,name,is_active,active_through_semester) VALUES(4,'expo','Expo',true,20271)"
        )
    )
    await kurs.set_requirement(2, 4, "on", manager=None, admin=True)
    await kurs.set_requirement(1, 2, "off", manager=None, admin=True)
    first = await kurs.get_course_detail(1, admin=True)
    assert first.candidates[0].groups == ["Expo"]
    await kurs.set_equivalence(2, 1, True)
    other = await kurs.get_course_detail(2, admin=True)
    assert other.equivalents[0].groups == ["Grøndahls", "Skjenkegruppen"]
    await kurs.set_active(1, False)
    other = await kurs.get_course_detail(2, admin=True)
    assert not other.equivalents[0].groups
    assert not other.equivalents[0].active
    first = await kurs.get_course_detail(1, admin=True)
    assert first.equivalents[0].groups == ["Expo"]


async def test_disabling_shared_requirement_only_changes_one_tree(session):
    from app.domain.courses.repository import CoursesRepository
    from app.domain.courses.service import CoursesService

    kurs = CoursesService(CoursesRepository())
    await session.execute(
        text("UPDATE public.groups SET parent_group_id=NULL WHERE id=3")
    )
    await session.execute(
        text("DELETE FROM public.course_completions WHERE volunteer_id=11")
    )
    await session.execute(
        text(
            "INSERT INTO public.volunteer_qualifications (volunteer_id,group_id,place_kind,status) VALUES (11,3,'skjenker','approved')"
        )
    )
    await kurs.set_requirement(1, GRONDAHLS, "on", manager=None, admin=True)
    leader = uuid4()
    await session.execute(
        text(
            "INSERT INTO public.group_admin_memberships(auth_user_id,group_id,created_at) VALUES (:leader,1,now())"
        ),
        {"leader": leader},
    )
    await kurs.set_requirement(1, SKJENKE, "inherit", manager=leader)
    service = _service()
    await _setup_stjernesalen(service)
    await service.save_group_settings(GroupSettings(GRONDAHLS, True, None), ADMIN)
    await service.save_template(
        Template(
            None,
            GRONDAHLS,
            1,
            "Kveld",
            4,
            time(22),
            time(2),
            True,
            [PlaceKind.SKIFTLEDER, PlaceKind.SKJENKER],
        ),
        ADMIN,
    )
    await service.generate_shifts(GRONDAHLS, WEEK, FRIDAY, ADMIN)
    pool = {
        m.volunteer_id: m for m in await service.get_pool(STJERNESALEN, WEEK, ADMIN)
    }
    assert not pool[SARA].missing_courses
    await service.place_volunteer((await _places(service))["skjenker1"], SARA, ADMIN)
    other = {m.volunteer_id: m for m in await service.get_pool(GRONDAHLS, WEEK, ADMIN)}
    assert [c.course_id for c in other[OLA].missing_courses] == [1]
    week = await service.get_week(GRONDAHLS, WEEK, ADMIN)
    with pytest.raises(ConfirmationRequiredError) as refused:
        await service.place_volunteer(week.shifts[0].places[1].place_id, OLA, ADMIN)
    assert [type(reason) for reason in refused.value.reasons] == [
        PrerequisiteNotMetError
    ]


async def test_parent_leader_and_equivalence_expiry(session):
    from app.domain.courses.repository import CoursesRepository
    from app.domain.courses.service import CoursesService

    kurs = CoursesService(CoursesRepository())
    leader = uuid4()
    for actor in [None, leader]:
        with pytest.raises(CourseRequirementAccessDeniedError):
            await kurs.set_requirement(1, 2, "off", manager=actor)
    await session.execute(
        text(
            "INSERT INTO public.group_admin_memberships (auth_user_id,group_id,created_at) VALUES (:id,1,now())"
        ),
        {"id": leader},
    )
    await kurs.set_requirement(1, 2, "off", manager=leader)
    await kurs.set_requirement(1, 1, "off", manager=leader)
    await kurs.set_requirement(1, 1, "on", manager=leader)
    detail = await kurs.get_course_detail(1, manager=leader)
    assert {g.group_id for g in detail.required_groups} == {1, 3}
    assert [g.group_id for g in detail.exceptions] == [2]
    await kurs.set_requirement(1, 2, "inherit", manager=leader)
    await session.execute(
        text("INSERT INTO public.courses (id,name) VALUES (2,'Digital')")
    )
    assert not await kurs.set_equivalence(1, 1, True)
    await kurs.set_equivalence(2, 1, True)
    service = _service()
    await _setup_stjernesalen(service)
    place = (await _places(service))["skjenker1"]
    for year in (2001, 2030):
        await kurs.create_course_completion(
            course_id=2, volunteer_id=SARA, year=year, term=1
        )
        with pytest.raises(ConfirmationRequiredError):
            await service.place_volunteer(place, SARA, ADMIN)
    await kurs.create_course_completion(
        course_id=2, volunteer_id=SARA, year=2026, term=2
    )
    await kurs.set_active(2, False)
    pool = {
        v.volunteer_id: v for v in await service.get_pool(STJERNESALEN, WEEK, ADMIN)
    }
    assert not pool[SARA].missing_courses
    await service.place_volunteer(place, SARA, ADMIN)


async def test_the_pool_is_the_same_in_a_week_without_shifts(session) -> None:
    service = _service()
    await _setup_stjernesalen(service)
    # Shifts are only made for the first two weeks.
    empty_week = date(2027, 2, 1)
    await session.execute(text("DELETE FROM public.volunteer_qualifications"))
    # Kari is approved here and Ola above. Even is skiftleder here and trains skjenkere. Sara is
    # in training, and has no Brannkurs.
    await session.execute(text("""
        INSERT INTO public.volunteer_qualifications (volunteer_id, group_id, place_kind, status)
        VALUES (10, 2, 'skjenker', 'approved'), (11, 1, 'skjenker', 'approved'),
               (12, 2, 'skiftleder', 'approved'), (12, 2, 'skjenker', 'approved'),
               (13, 2, 'skjenker', 'in_training')
    """))

    assert (await service.get_week(STJERNESALEN, empty_week, ADMIN)).shifts == []
    pool = {m.volunteer_id: m for m in await service.get_pool(STJERNESALEN, empty_week, ADMIN)}

    skjenker, skiftleder = PlaceKind.SKJENKER, PlaceKind.SKIFTLEDER
    assert pool[KARI].qualifications == {skjenker: QualificationStatus.APPROVED}
    assert pool[KARI].approved_above == []
    assert pool[OLA].approved_above == [skjenker]
    assert pool[EVEN].trains == [skiftleder, skjenker]
    assert pool[SARA].qualifications == {skjenker: QualificationStatus.IN_TRAINING}
    assert [(t.place_kind, t.done, t.required) for t in pool[SARA].training] == [(skjenker, 0, 3)]
    assert [c.course_id for c in pool[SARA].missing_courses] == [BRANNKURS]
    # What doesn't depend on the shifts is as in a week that has them.
    for member in await service.get_pool(STJERNESALEN, WEEK, ADMIN):
        same = pool[member.volunteer_id]
        assert same.qualifications == member.qualifications
        assert same.approved_above == member.approved_above
        assert same.trains == member.trains
        assert same.training == member.training
        assert same.missing_courses == member.missing_courses


async def test_a_week_off_shows_in_a_week_without_shifts(session) -> None:
    service = _service()
    await _setup_stjernesalen(service)
    empty_week = date(2027, 2, 1)
    await service.set_week_off(KARI, empty_week, True, ADMIN)

    pool = {m.volunteer_id: m for m in await service.get_pool(STJERNESALEN, empty_week, ADMIN)}

    assert pool[KARI].week_off is True
    assert pool[EVEN].week_off is False


@pytest.mark.parametrize("change", ["age", "overlap", "cancelled", "local"])
async def test_a_stale_visiting_ask_follows_ledige(session, change) -> None:
    service = _service()
    await _setup_stjernesalen(service)
    shift = (await _places(service))["shift"]
    await service.publish_week(STJERNESALEN, WEEK, ADMIN)
    ola = Actor(uuid4(), volunteer_id=OLA)
    free = await service.list_free_places(OLA, WEEK, FRIDAY, ola)
    assert {row.action for row in free} == {"request"}

    if change == "age":
        await session.execute(text("UPDATE public.shift_venues SET min_age = 30"))
        error = AgeRequirementNotMetError
    elif change == "overlap":
        await service.save_group_settings(GroupSettings(GRONDAHLS, True, SKJENKE), ADMIN)
        await service.save_template(
            Template(None, GRONDAHLS, 1, "Kveld", 4, time(22), time(2), True,
                     [PlaceKind.SKIFTLEDER, PlaceKind.SKJENKER]),
            ADMIN,
        )
        await service.generate_shifts(GRONDAHLS, WEEK, FRIDAY, ADMIN)
        other = (await service.get_week(GRONDAHLS, WEEK, ADMIN)).shifts[0]
        await service.place_volunteer(other.places[1].place_id, OLA, ADMIN)
        error = OverlappingShiftError
    elif change == "cancelled":
        await service.repository.cancel_shift(shift)
        error = ShiftCancelledError
    else:
        await session.execute(text(
            "UPDATE public.volunteer_qualifications SET group_id = 3 WHERE volunteer_id = 11"
        ))
        error = NotPermittedError

    free = await service.list_free_places(OLA, WEEK, FRIDAY, ola)
    if change in {"age", "overlap"}:
        assert free and all(row.action is None for row in free)
        assert all(any(isinstance(r, error) for r in row.refusals) for row in free)
    else:
        assert free == []
    with pytest.raises(error) as refused:
        await service.set_wishes(OLA, [(shift, WishAnswer.WANT)], ola)
    if change == "overlap":
        assert refused.value.unpublished
        assert refused.value.shift_id == other.shift_id
    assert await service.repository.wishes({OLA}, [shift]) == []


@pytest.mark.parametrize("change", ["qualification", "verv", "cancelled", "planning", "trial"])
async def test_withdraw_only_own_want_before_start_even_after_losing_access(session, change) -> None:
    service = _service()
    await _setup_stjernesalen(service)
    shift = (await _places(service))["shift"]
    kari = Actor(uuid4(), volunteer_id=KARI)
    if change == "planning":
        await service.set_wishes(KARI, [(shift, WishAnswer.WANT)], kari)
    await service.publish_week(STJERNESALEN, WEEK, ADMIN)
    withdraw = [(shift, WishAnswer.CANNOT)]
    if change != "planning":
        await service.set_wishes(KARI, withdraw, kari)
        assert await service.repository.wishes({KARI}, [shift]) == []
        await service.set_wishes(KARI, [(shift, WishAnswer.WANT)], kari)
    if change == "qualification":
        await session.execute(text("DELETE FROM public.volunteer_qualifications WHERE volunteer_id = 10"))
    elif change == "verv":
        await session.execute(text("DELETE FROM public.role_assignments WHERE volunteer_id = 10"))
    elif change == "cancelled":
        await service.repository.cancel_shift(shift)
    elif change == "trial":
        await session.execute(text("""
            INSERT INTO public.volunteer_application_invites
                (token, email, source, status, trial_shift_attended, trial_started_at, trial_ends_at,
                 promoted_volunteer_id, trial_assignment_id, created_at)
            SELECT 'trial-04', 'trial04@example.invalid', 'test', 'trial', false,
                   '2027-01-03 12:00+01', '2027-01-10 12:00+01', 10, id, now()
            FROM public.role_assignments WHERE volunteer_id = 10
        """))

    with pytest.raises(NotPermittedError):
        await service.set_wishes(KARI, withdraw, Actor(uuid4(), volunteer_id=OLA))
    if change == "verv":
        with pytest.raises(NotFoundError):
            await service.set_wishes(KARI, [*withdraw, (shift, WishAnswer.WANT)], kari)
    started = ShiftsService(ShiftsRepository(), clock=lambda: at(15, 20))
    with pytest.raises(ShiftStartedError):
        await started.set_wishes(KARI, withdraw, kari)
    await service.set_wishes(KARI, withdraw, kari)
    rows = await service.repository.wishes({KARI}, [shift])
    assert [row["answer"] for row in rows] == [WishAnswer.CANNOT.value]


@pytest.mark.parametrize("published", [True, False])
async def test_cancelled_shift_leaves_earlier_draft_wish_unchanged(session, published) -> None:
    service = _service()
    await _setup_stjernesalen(service)
    draft = (await _places(service))["shift"]
    next_week = date(2027, 1, 18)
    later = (await service.get_week(STJERNESALEN, next_week, ADMIN)).shifts[0].shift_id
    if published:
        await service.publish_week(STJERNESALEN, next_week, ADMIN)
    kari = Actor(uuid4(), volunteer_id=KARI)
    await service.set_wishes(KARI, [(draft, WishAnswer.CAN)], kari)
    await service.repository.cancel_shift(later)
    with pytest.raises(ShiftCancelledError):
        await service.set_wishes(KARI, [(draft, WishAnswer.WANT), (later, WishAnswer.WANT)], kari)
    rows = await service.repository.wishes({KARI}, [draft, later])
    assert [(r["shift_id"], r["answer"]) for r in rows] == [(draft, WishAnswer.CAN.value)]


async def _start_trial(session) -> None:
    await session.execute(text('''
        INSERT INTO public.volunteer_application_invites
            (token, email, source, status, trial_shift_attended, trial_started_at, trial_ends_at,
             promoted_volunteer_id, trial_assignment_id, created_at)
        SELECT 'trial-04', 'trial04@example.invalid', 'test', 'trial', false,
               '2027-01-03 12:00+01', '2027-01-25 12:00+01', 10, id, now()
        FROM public.role_assignments WHERE volunteer_id = 10
    '''))


@pytest.mark.parametrize("previous_can", [False, True])
async def test_published_trial_saves_cannot_without_a_want(session, previous_can) -> None:
    service = _service()
    await _setup_stjernesalen(service)
    shift = (await _places(service))["shift"]
    kari = Actor(uuid4(), volunteer_id=KARI)
    await _start_trial(session)
    await service.publish_week(STJERNESALEN, WEEK, ADMIN)
    if previous_can:
        await service.set_wishes(KARI, [(shift, WishAnswer.CAN)], kari)

    await service.set_wishes(KARI, [(shift, WishAnswer.CANNOT)], kari)
    rows = await service.repository.wishes({KARI}, [shift])
    assert [row["answer"] for row in rows] == [WishAnswer.CANNOT.value]


@pytest.mark.parametrize("cancelled", [False, True])
async def test_published_trial_cannot_respects_shift_state(session, cancelled) -> None:
    service = _service()
    await _setup_stjernesalen(service)
    shift = (await _places(service))["shift"]
    kari = Actor(uuid4(), volunteer_id=KARI)
    await _start_trial(session)
    await service.publish_week(STJERNESALEN, WEEK, ADMIN)
    if cancelled:
        await service.repository.cancel_shift(shift)
    else:
        service = ShiftsService(ShiftsRepository(), clock=lambda: at(15, 20))
    with pytest.raises(ShiftCancelledError if cancelled else ShiftStartedError):
        await service.set_wishes(KARI, [(shift, WishAnswer.CANNOT)], kari)
    assert await service.repository.wishes({KARI}, [shift]) == []


@pytest.mark.parametrize("published", [True, False])
async def test_cancelled_shift_refuses_can_but_allows_withdrawal(session, published) -> None:
    service = _service()
    await _setup_stjernesalen(service)
    shift = (await _places(service))["shift"]
    kari = Actor(uuid4(), volunteer_id=KARI)
    if published:
        await _start_trial(session)
        await service.publish_week(STJERNESALEN, WEEK, ADMIN)
        await service.set_wishes(KARI, [(shift, WishAnswer.CAN)], kari)
    await service.set_wishes(KARI, [(shift, WishAnswer.WANT)], kari)
    await service.repository.cancel_shift(shift)
    with pytest.raises(ShiftCancelledError):
        await service.set_wishes(KARI, [(shift, WishAnswer.CAN)], kari)
    await service.set_wishes(KARI, [(shift, WishAnswer.CANNOT)], kari)
    rows = await service.repository.wishes({KARI}, [shift])
    assert [row["answer"] for row in rows] == [WishAnswer.CANNOT.value]


@pytest.mark.parametrize("back_to_draft", [False, True])
async def test_legacy_wish_batch_rejects_publication_during_save(
    e2e_engine, clean_database, monkeypatch, back_to_draft
) -> None:
    from tests.e2e.test_shifts_concurrency import NEXT_WEEK, _in_own_transaction, _shift_ids

    async with e2e_engine.begin() as conn:
        await conn.execute(text("TRUNCATE public.shift_venues, public.courses RESTART IDENTITY CASCADE"))

    async def setup(service):
        from app.db.session import current_session

        await _seed(current_session())
        await _setup_stjernesalen(service)
        return await _shift_ids(service)

    first, second = await _in_own_transaction(e2e_engine, setup)
    kari = Actor(uuid4(), volunteer_id=KARI)

    async def publish(service):
        await service.publish_week(STJERNESALEN, NEXT_WEEK, ADMIN)
        if back_to_draft:
            await service.unpublish_week(STJERNESALEN, NEXT_WEEK, ADMIN)

    async def save(service):
        repo = service.repository
        weeks_of = repo.weeks_of

        async def publish_after_read(keys):
            before = await weeks_of(keys)
            monkeypatch.setattr(repo, "weeks_of", weeks_of)
            await _in_own_transaction(e2e_engine, publish)
            return before

        monkeypatch.setattr(repo, "weeks_of", publish_after_read)
        with pytest.raises(WeekChangedError):
            await service.set_wishes(
                KARI, [(first, WishAnswer.CAN), (second, WishAnswer.WANT)], kari
            )
        # Catch inside the transaction so a rollback cannot mask a partial save.
        assert await repo.wishes({KARI}, [first, second]) == []

    await _in_own_transaction(e2e_engine, save)

    async def verify(service):
        week = await service.get_week(STJERNESALEN, NEXT_WEEK, ADMIN)
        assert week.shifts[0].requested_by == []
        assert await service.repository.wishes({KARI}, [first, second]) == []

    await _in_own_transaction(e2e_engine, verify)


@pytest.mark.parametrize("published", [False, True])
async def test_legacy_put_hides_missing_and_inaccessible_shifts_alike(
    e2e_engine, clean_database, monkeypatch, published
) -> None:
    import httpx

    from app.dependencies import get_shifts_service
    from app.main import create_app

    async with e2e_engine.begin() as conn:
        await conn.execute(text("TRUNCATE public.shift_venues, public.courses RESTART IDENTITY CASCADE"))
    async with AsyncSession(e2e_engine) as session, session.begin():
        token = set_request_session(session)
        try:
            await _seed(session)
            await _setup_stjernesalen(_service())
            visible, hidden = (await session.scalars(
                text("SELECT id FROM public.shifts ORDER BY starts_at")
            )).all()
            monday = date(2027, 1, 18)
            if published:
                repo = ShiftsRepository()
                await repo.lock_week(GRONDAHLS, monday)
                await repo.set_week_state(GRONDAHLS, monday, WeekState.PUBLISHED.value)
            await session.execute(
                text("UPDATE public.shifts SET group_id=3 WHERE id=:id"), {"id": hidden}
            )
        finally:
            reset_request_session(token)

    app = create_app()
    app.dependency_overrides[get_shifts_service] = _service
    bearer = app.state.container.mobile_card_service.sessions.build_token({"person_id": KARI})
    client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        headers={"Authorization": f"Bearer {bearer}"},
    )

    async def refused(*ids):
        answers = [{"shift_id": sid, "answer": "want"} for sid in ids]
        result = await client.put("/api/v1/mobile-card/shifts/wishes", json={"answers": answers})
        assert result.status_code == 404, result.text
        return result.json()

    absent = hidden + 10000
    try:
        async with client:
            expected = await refused(hidden)
            assert expected["data"]["item_id"] == hidden
            assert await refused(absent, hidden) == expected
            assert await refused(visible, hidden, absent) == expected
            async with e2e_engine.begin() as conn:
                await conn.execute(
                    text("UPDATE public.shifts SET cancelled=true WHERE id=:id"), {"id": visible}
                )
            assert await refused(visible, hidden) == expected

            # While the writer waits, a different session changes the hidden Week.
            weeks_of = ShiftsRepository.weeks_of

            async def bump_after_snapshot(repo, keys):
                before = await weeks_of(repo, keys)
                monkeypatch.setattr(ShiftsRepository, "weeks_of", weeks_of)
                async with AsyncSession(e2e_engine) as other, other.begin():
                    token = set_request_session(other)
                    try:
                        writer = ShiftsRepository()
                        await writer.lock_week(GRONDAHLS, monday)
                        await writer.bump_week(GRONDAHLS, monday, None)
                    finally:
                        reset_request_session(token)
                return before

            monkeypatch.setattr(ShiftsRepository, "weeks_of", bump_after_snapshot)
            assert await refused(hidden) == expected
            assert ShiftsRepository.weeks_of is weeks_of
            async with e2e_engine.begin() as conn:
                assert await conn.scalar(text("SELECT count(*) FROM public.shift_wishes")) == 0
                await conn.execute(text("DELETE FROM public.shifts WHERE id=:id"), {"id": hidden})
            assert await refused(visible, hidden, absent) == expected
    finally:
        await app.state.container.database_runtime_manager.aclose()


@pytest.mark.parametrize("action", ["list", "save"])
async def test_one_access_snapshot_per_visiting_ask_batch(session, monkeypatch, action) -> None:
    service = _service()
    await _setup_stjernesalen(service)
    shift = (await _places(service))["shift"]
    await service.publish_week(STJERNESALEN, WEEK, ADMIN)
    ola = Actor(uuid4(), volunteer_id=OLA)

    # Visibility and the placement rules must agree even if a Trial changes during the request.
    reads = []

    def track(name):
        original = getattr(service.repository, name)

        async def read(ids, *args):
            if ids == OLA or isinstance(ids, set) and OLA in ids:
                reads.append("membership" if name != "trials" else "trial")
            return await original(ids, *args)

        monkeypatch.setattr(service.repository, name, read)

    for name in ("member_group_ids", "memberships", "trials"):
        track(name)
    if action == "list":
        assert await service.list_free_places(OLA, WEEK, FRIDAY, ola)
    else:
        await service.set_wishes(OLA, [(shift, WishAnswer.WANT)], ola)
    assert sorted(reads) == ["membership", "trial"]


async def _cover_case(session, *, kitchen=False, visiting=False):
    service = _service()
    await _setup_stjernesalen(service)
    kind = PlaceKind.KOKK if kitchen else PlaceKind.SKJENKER
    if kitchen:
        await session.execute(text("""
            INSERT INTO public.volunteer_qualifications (volunteer_id, group_id, place_kind, status)
            VALUES (10, 3, 'kokk', 'approved')
        """))
        await session.execute(text("UPDATE public.groups SET slug='kjokken', name='Kjøkken' WHERE id=3"))
    await service.save_group_settings(GroupSettings(GRONDAHLS, True, SKJENKE), ADMIN)
    for title, start, end in [("Kveld", 22, 2), ("Tidlig", 12, 15)]:
        await service.save_template(
            Template(None, GRONDAHLS, 1, title, 4, time(start), time(end), True,
                     [kind, kind, kind] if kitchen else [PlaceKind.SKIFTLEDER, kind, kind]), ADMIN,
        )
    await service.generate_shifts(GRONDAHLS, WEEK, FRIDAY, ADMIN)
    if not visiting:
        await session.execute(text("""
            INSERT INTO public.role_assignments (volunteer_id,group_id,role_id,semester,contract_signed)
            VALUES (10,3,2,20271,true)
        """))
    early, late = (await service.get_week(GRONDAHLS, WEEK, ADMIN)).shifts
    original = (await _places(service))["skjenker1"]
    actor = Actor(uuid4(), volunteer_id=KARI)
    for group in (STJERNESALEN, GRONDAHLS):
        await service.publish_week(group, WEEK, ADMIN)
    return service, actor, original, early, late


@pytest.mark.parametrize("approver", [STJERNESALEN, GRONDAHLS])
@pytest.mark.parametrize("kitchen", [False, True])
async def test_simultaneous_work_requires_approval_even_after_cover(session, approver, kitchen) -> None:
    service, actor, original, early, late = await _cover_case(session, kitchen=kitchen)
    target = late.places[0 if kitchen else 1].place_id
    await service.set_wishes(KARI, [(late.shift_id, WishAnswer.WANT)], actor)
    await _absent(service, original, KARI)

    async def action():
        return next(r.action for r in await service.list_free_places(KARI, WEEK, FRIDAY, actor)
                    if r.place_id == target)

    for covered in (False, True):
        if covered:
            await service.place_volunteer(original, OLA, ADMIN)
        assert await action() is None
        assert not any(s.volunteer_id == KARI for s in await service.suggest_placements(GRONDAHLS, WEEK, ADMIN))
        with pytest.raises(OverlappingShiftError):
            await service.place_volunteer(target, KARI, actor)
        with pytest.raises(AbsenceApprovalRequiredError) as refused:
            await service.place_volunteer(target, KARI, ADMIN, override=True)
        assert vars(refused.value) == {}
        assert (await service.check_placement(original, KARI, actor)).refusals
    assert not (await service.check_placement(early.places[1].place_id, KARI, actor)).refusals
    with pytest.raises(NotPermittedError):
        await service.approve_simultaneous_work(approver, await _approval_target(service, target), KARI, actor)
    planner = await _leader_of(session, approver)
    await service.approve_simultaneous_work(approver, await _approval_target(service, target), KARI, planner)
    assert await action() == "take"
    if approver == STJERNESALEN:
        with pytest.raises(NotPermittedError):
            await service.place_volunteer(target, KARI, planner)
    await session.execute(text("UPDATE public.volunteer_records SET birth_date='2010-01-01' WHERE id=10"))
    await session.execute(text("UPDATE public.shift_venues SET min_age=20 WHERE id=1"))
    with pytest.raises(AgeRequirementNotMetError):
        await service.place_volunteer(target, KARI, ADMIN, override=True)
    await session.execute(text("UPDATE public.shift_venues SET min_age=NULL WHERE id=1"))
    await session.execute(text("UPDATE public.volunteer_records SET birth_date='2000-01-01' WHERE id=10"))
    assert not any(s.volunteer_id == KARI for s in await service.suggest_placements(GRONDAHLS, WEEK, ADMIN))
    with pytest.raises(OverlappingShiftError):
        await service.place_volunteer(late.places[2].place_id, KARI, actor)
    await service.place_volunteer(target, KARI, actor)
    result = (await service.get_week(GRONDAHLS, WEEK, ADMIN)).shifts[1]
    await service.remove_placement(result.places[0 if kitchen else 1].placements[0].placement_id, ADMIN)
    assert await action() is None


async def test_ask_supersedes_history_only_for_this_shift(session) -> None:
    service = _service()
    await _setup_stjernesalen(service)
    actor = Actor(uuid4(), volunteer_id=KARI)
    sid = (await _places(service))["shift"]
    await service.set_wishes(KARI, [(sid, WishAnswer.CAN)], actor)
    await service.publish_week(STJERNESALEN, WEEK, ADMIN)

    async def board():
        return (await service.get_week(STJERNESALEN, WEEK, ADMIN)).shifts[0]

    assert (await board()).previous_wishes == [KARI]
    assert not (await board()).ask_revisions
    assert not await service.suggest_placements(STJERNESALEN, WEEK, ADMIN)
    for answer in (WishAnswer.WANT, WishAnswer.CANNOT, WishAnswer.WANT):
        await service.set_wishes(KARI, [(sid, answer)], actor)
        shift = await board()
        assert not shift.previous_wishes
        assert shift.requested_by == ([KARI] if answer == WishAnswer.WANT else [])
        if answer == WishAnswer.WANT:
            suggestions = await service.suggest_placements(STJERNESALEN, WEEK, ADMIN)
            assert [s.ask_revision for s in suggestions] == [shift.ask_revisions[KARI]]
        else:
            assert not shift.ask_revisions
        if answer == WishAnswer.CANNOT:
            assert not await service.suggest_placements(STJERNESALEN, WEEK, ADMIN)
            with pytest.raises(WishChangedError):
                await service.place_volunteer(shift.places[1].place_id, KARI, ADMIN, from_suggestion=True)
            assert await session.scalar(text(
                "SELECT planning_answer FROM public.shift_wishes WHERE volunteer_id=10 AND shift_id=:sid"
            ), {"sid": sid}) == "can"


@pytest.mark.parametrize("mode", ["extend", "shorten", "move", "boundary", "cancel"])
async def test_final_interval_survives_cover(session, mode):
    service, actor, original, _, late = await _cover_case(session)
    target = late.places[1].place_id
    pid = (await service.place_volunteer(original, KARI, ADMIN)).placement.placement_id
    if mode in ("extend", "move", "boundary"):
        await service.set_placement_times(pid, None, at(15, 22), ADMIN)
    await service.report_absence(pid, actor)
    if mode == "extend":
        await service.set_placement_times(pid, None, None, ADMIN)
    if mode == "shorten":
        await service.set_placement_times(pid, None, at(15, 22), ADMIN)
    if mode == "move":
        original = (await _places(service))["skjenker2"]
        await service.move_placement(pid, original, ADMIN)
    if mode == "cancel":
        await service.cancel_shift((await _places(service))["shift"], ADMIN)
    for covered in (False, True):
        if covered and mode != "cancel":
            await service.place_volunteer(original, OLA, ADMIN)
        rows = await service.list_free_places(KARI, WEEK, FRIDAY, actor)
        action = next(r.action for r in rows if r.place_id == target)
        if mode in ("extend", "move"):
            assert action is None
            with pytest.raises(OverlappingShiftError):
                await service.place_volunteer(target, KARI, actor)
        else:
            assert action == "take"
            if covered:
                await service.place_volunteer(target, KARI, actor)


async def test_visiting_ask_uses_approved_second_place(session):
    service, actor, original, _, late = await _cover_case(session, visiting=True)
    await _absent(service, original, KARI)
    await service.place_volunteer(original, OLA, ADMIN)
    first, second = late.places[1:]
    target = await _approval_target(service, second.place_id)
    await service.approve_simultaneous_work(STJERNESALEN, target, KARI, ADMIN)
    rows = await service.list_free_places(KARI, WEEK, FRIDAY, actor)
    assert any(r.place_id == second.place_id and r.action == "request" for r in rows)
    await service.set_wishes(KARI, [(late.shift_id, WishAnswer.WANT)], actor)
    assert (await service.get_week(GRONDAHLS, WEEK, ADMIN)).shifts[1].requested_by == [KARI]
    with pytest.raises(AbsenceApprovalRequiredError):
        await service.place_volunteer(first.place_id, KARI, ADMIN, override=True)


@pytest.mark.parametrize("prior", [None, WishAnswer.CAN, WishAnswer.WANT])
async def test_planning_history_survives_repeated_asks(session, prior):
    service = _service()
    await _setup_stjernesalen(service)
    actor = Actor(uuid4(), volunteer_id=KARI)
    sid = (await _places(service))["shift"]
    if prior:
        await service.set_wishes(KARI, [(sid, prior)], actor)
    await service.publish_week(STJERNESALEN, WEEK, ADMIN)
    for answer in (WishAnswer.WANT, WishAnswer.CANNOT) * 2:
        await service.set_wishes(KARI, [(sid, answer)], actor)
        assert await session.scalar(text(
            "SELECT planning_answer FROM public.shift_wishes WHERE volunteer_id=10 AND shift_id=:sid"
        ), {"sid": sid}) == prior
        assert not (await service.get_week(STJERNESALEN, WEEK, ADMIN)).shifts[0].previous_wishes


async def test_wrong_occupied_or_stale_target_never_grants_approval(session):
    service, actor, original, _, late = await _cover_case(session)
    await _absent(service, original, KARI)
    await service.place_volunteer(original, OLA, ADMIN)
    planner = await _leader_of(session, STJERNESALEN)
    first, second = late.places[1:]
    intended = await _approval_target(service, first.place_id)
    for changed in (
        replace(intended, place_id=second.place_id),
        replace(intended, group_name="Kjøkken"),
        replace(intended, starts_at=at(15, 21)),
    ):
        with pytest.raises(NotPermittedError):
            await service.approve_simultaneous_work(STJERNESALEN, changed, KARI, planner)
    holder = await service.place_volunteer(second.place_id, EVEN, ADMIN, override=True)
    occupied = await _approval_target(service, second.place_id)
    with pytest.raises(NotPermittedError):
        await service.approve_simultaneous_work(STJERNESALEN, occupied, KARI, planner)
    await service.remove_placement(holder.placement.placement_id, ADMIN)
    for stale in (intended, occupied):
        with pytest.raises(NotPermittedError):
            await service.approve_simultaneous_work(STJERNESALEN, stale, KARI, planner)
        with pytest.raises(OverlappingShiftError):
            await service.place_volunteer(stale.place_id, KARI, actor)
    # Even a correct grant expires when someone else fills that vacancy.
    fresh = await _approval_target(service, first.place_id)
    await service.approve_simultaneous_work(STJERNESALEN, fresh, KARI, planner)
    holder = await service.place_volunteer(first.place_id, EVEN, ADMIN, override=True)
    await service.remove_placement(holder.placement.placement_id, ADMIN)
    with pytest.raises(OverlappingShiftError):
        await service.place_volunteer(first.place_id, KARI, actor)


@pytest.mark.parametrize("to_evening", [True, False])
async def test_move_changes_workplace_and_time(session, to_evening):
    service, actor, original, early, late = await _cover_case(session)
    # Move an absent Stjernesalen Placement to Grøndahls, then cover it there.
    # The old Stjernesalen Shift should now be evaluated against the new interval.
    pid = await _absent(service, original, KARI)
    destination = (late if to_evening else early).places[1].place_id
    await service.move_placement(pid, destination, ADMIN)
    await service.place_volunteer(destination, OLA, ADMIN)
    rows = await service.list_free_places(KARI, WEEK, FRIDAY, actor)
    row = next(r for r in rows if r.place_id == original)
    if to_evening:
        assert row.action is None
        assert any(isinstance(r, OverlappingShiftError) for r in row.refusals)
        with pytest.raises(OverlappingShiftError):
            await service.place_volunteer(original, KARI, actor)
    else:
        assert row.action == "take"
        await service.place_volunteer(original, KARI, actor)


async def test_approval_does_not_follow_a_revised_interval(session):
    service, actor, original, _, late = await _cover_case(session)
    pid = await _absent(service, original, KARI)
    target = await _approval_target(service, late.places[1].place_id)
    await service.approve_simultaneous_work(STJERNESALEN, target, KARI, ADMIN)
    await service.set_placement_times(pid, at(15, 21), None, ADMIN)
    await service.place_volunteer(original, OLA, ADMIN)
    with pytest.raises(OverlappingShiftError):
        await service.place_volunteer(target.place_id, KARI, actor)


async def test_returning_holder_closes_the_approved_vacancy(session):
    service, actor, original, _, late = await _cover_case(session)
    await _absent(service, original, KARI)
    await service.place_volunteer(original, OLA, ADMIN)
    place_id = late.places[1].place_id
    holder = await service.place_volunteer(place_id, EVEN, ADMIN, override=True)
    pid = holder.placement.placement_id
    await service.report_absence(pid, ADMIN)
    target = await _approval_target(service, place_id)
    await service.approve_simultaneous_work(STJERNESALEN, target, KARI, ADMIN)
    await service.withdraw_absence(pid, ADMIN)
    await service.remove_placement(pid, ADMIN)
    with pytest.raises(OverlappingShiftError):
        await service.place_volunteer(place_id, KARI, actor)


@pytest.mark.parametrize("prior", [None, WishAnswer.CANNOT, WishAnswer.CAN, WishAnswer.WANT])
@pytest.mark.parametrize("withdraw", [False, True])
async def test_self_take_never_creates_or_revives_a_planning_wish(session, prior, withdraw):
    service = _service()
    await _setup_stjernesalen(service)
    actor = Actor(uuid4(), volunteer_id=KARI)
    places = await _places(service)
    sid = places["shift"]
    if prior is not None:
        await service.set_wishes(KARI, [(sid, prior)], actor)
    await service.publish_week(STJERNESALEN, WEEK, ADMIN)
    if withdraw:
        await service.set_wishes(KARI, [(sid, WishAnswer.WANT)], actor)
        await service.set_wishes(KARI, [(sid, WishAnswer.CANNOT)], actor)

    for _ in range(2):
        result = await service.place_volunteer(places["skjenker1"], KARI, actor)
        assert not (await service.get_week(STJERNESALEN, WEEK, ADMIN)).shifts[0].previous_wishes
        await service.remove_placement(result.placement.placement_id, ADMIN)
        shift = (await service.get_week(STJERNESALEN, WEEK, ADMIN)).shifts[0]
        visible = not withdraw and prior in (WishAnswer.CAN, WishAnswer.WANT)
        assert shift.previous_wishes == ([KARI] if visible else [])
        assert not shift.requested_by
        assert not await service.suggest_placements(STJERNESALEN, WEEK, ADMIN)
        assert await session.scalar(text("""
            SELECT CASE WHEN planning_captured THEN planning_answer ELSE answer END
            FROM public.shift_wishes WHERE shift_id=:sid AND volunteer_id=10
        """), {"sid": sid}) == prior


async def test_inherited_planning_wish_survives_self_take(session):
    service = _service()
    await _setup_stjernesalen(service)
    actor = Actor(uuid4(), volunteer_id=KARI)
    places = await _places(service)
    await service.set_weekday_wish(KARI, FRIDAY.weekday(), WishAnswer.CAN, actor)
    await service.publish_week(STJERNESALEN, WEEK, ADMIN)
    result = await service.place_volunteer(places["skjenker1"], KARI, actor)
    await service.remove_placement(result.placement.placement_id, ADMIN)
    assert (await service.get_week(STJERNESALEN, WEEK, ADMIN)).shifts[0].previous_wishes == [KARI]


async def test_upgrade_distinguishes_legacy_actions_from_planning(session):
    import runpy
    from pathlib import Path

    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    service = _service()
    await _setup_stjernesalen(service)
    places = await _places(service)
    sid = places["shift"]
    await service.publish_week(STJERNESALEN, WEEK, ADMIN)
    migration = runpy.run_path(str(
        Path(__file__).resolve().parents[2] / "migrations/versions/20261222_1818_shift_absences.py"
    ))

    def migrate(connection, direction):
        with Operations.context(MigrationContext.configure(connection)):
            migration[direction]()

    # Insert real legacy rows while the history columns do not exist. At the
    # publication boundary a WANT already counts as an Ask.
    connection = await session.connection()
    await connection.run_sync(migrate, "downgrade")
    await session.execute(text("""
        INSERT INTO public.shift_wishes (volunteer_id, shift_id, answer, updated_at)
        SELECT v.id, :sid, v.answer, w.published_at + v.delta * interval '1 second'
        FROM public.shift_weeks w
        CROSS JOIN (VALUES (10, 'want', 0), (11, 'can', 1),
                           (12, 'can', -1), (13, 'want', -1)) v(id, answer, delta)
        WHERE w.group_id=2 AND w.week_start=:monday
    """), {"sid": sid, "monday": WEEK})
    await connection.run_sync(migrate, "upgrade")
    shift = (await service.get_week(STJERNESALEN, WEEK, ADMIN)).shifts[0]
    assert shift.requested_by == [KARI]
    assert shift.previous_wishes == [EVEN, SARA]
    actor = Actor(uuid4(), volunteer_id=KARI)
    await service.set_wishes(KARI, [(sid, WishAnswer.CANNOT)], actor)
    rows = (await session.execute(text("""
        SELECT volunteer_id, planning_captured, planning_answer
        FROM public.shift_wishes WHERE shift_id=:sid ORDER BY volunteer_id
    """), {"sid": sid})).all()
    assert rows == [(KARI, True, None), (OLA, True, None), (EVEN, False, None), (SARA, False, None)]
    shift = (await service.get_week(STJERNESALEN, WEEK, ADMIN)).shifts[0]
    assert not shift.requested_by
    assert shift.previous_wishes == [EVEN, SARA]


async def test_ask_choice_needs_a_current_ask_and_separate_absence_approval(session):
    service, actor, original, _, late = await _cover_case(session)
    place = late.places[1].place_id
    planner = await _leader_of(session, GRONDAHLS)
    with pytest.raises(WishChangedError):
        await service.place_volunteer(place, KARI, planner, from_ask=True)
    await service.set_wishes(KARI, [(late.shift_id, WishAnswer.WANT)], actor)
    await _absent(service, original, KARI)
    await service.place_volunteer(original, OLA, ADMIN)
    with pytest.raises(AbsenceApprovalRequiredError):
        await service.place_volunteer(place, KARI, planner, from_ask=True)
    target = await _approval_target(service, place)
    board = await service.get_week(GRONDAHLS, WEEK, planner)
    revision = next(s for s in board.shifts if s.shift_id == late.shift_id).ask_revisions[KARI]
    with pytest.raises(NotPermittedError):
        await service.place_volunteer(place, KARI, actor, ask_revision=revision)
    await service.approve_simultaneous_work(GRONDAHLS, target, KARI, planner)
    await service.set_wishes(KARI, [(late.shift_id, WishAnswer.CANNOT)], actor)
    with pytest.raises(WishChangedError):
        await service.place_volunteer(place, KARI, planner, from_ask=True)
    await service.set_wishes(KARI, [(late.shift_id, WishAnswer.WANT)], actor)
    with pytest.raises(WishChangedError):
        await service.place_volunteer(place, KARI, planner, ask_revision=revision)
    placed = await service.place_volunteer(place, KARI, planner, from_ask=True)
    assert placed.placement.volunteer_id == KARI


async def test_only_current_planners_of_the_shift_bar_read_absence_reasons(session) -> None:
    service = ShiftsService(
        ShiftsRepository(), clock=lambda: NOW, absence_planner_roles={STJERNESALEN: {3, 4}, GRONDAHLS: {2}}
    )
    await _setup_stjernesalen(service)
    bar_leader, personnel, shift_leader, visitor_leader = [Actor(uuid4()) for _ in range(4)]
    await session.execute(text("""
        INSERT INTO public.assignment_roles (id, name, group_id, penguin_points)
        VALUES (3, 'Barleder', 2, 1), (4, 'Personalansvarlig', 2, 1)
    """))
    await session.execute(text("""
        INSERT INTO public.role_assignments (volunteer_id, group_id, role_id, semester, contract_signed)
        VALUES (10, 2, 3, 20271, true), (13, 2, 4, 20271, true), (12, 2, 3, 20262, true)
    """))
    for actor, volunteer, group in [
        (bar_leader, KARI, STJERNESALEN), (personnel, SARA, STJERNESALEN),
        (shift_leader, EVEN, SKJENKE), (visitor_leader, OLA, GRONDAHLS),
    ]:
        await session.execute(text("""
            INSERT INTO public.user_accounts (volunteer_id, auth_user_id, username, email, role,
                onboarding_status, created_at, updated_at)
            VALUES (:id, :auth, :name, :email, 'Gruppeadmin', 'active', now(), now())
        """), {"id": volunteer, "auth": actor.auth_user_id, "name": str(volunteer),
               "email": f"{volunteer}@example.test"})
        await session.execute(text("""
            INSERT INTO public.group_admin_memberships (auth_user_id, group_id, created_at)
            VALUES (:auth, :group, now())
        """), {"auth": actor.auth_user_id, "group": group})

    place = (await _places(service))["skjenker1"]
    visitor = await service.place_volunteer(place, OLA, bar_leader)
    await service.publish_week(STJERNESALEN, WEEK, bar_leader)
    await service.report_absence(visitor.placement.placement_id, Actor(None, volunteer_id=OLA), "fixture")

    async def holder(actor, reader=service):
        board = await reader.get_week(STJERNESALEN, WEEK, actor)
        [placement] = board.shifts[0].places[1].placements
        return placement

    for planner in (bar_leader, personnel):
        absent = await holder(planner)
        assert absent.absent and absent.absence_message == "fixture"
    for leader in (shift_leader, ADMIN):
        absent = await holder(leader)
        assert absent.absent and absent.absence_message is None
    assert (await holder(bar_leader, _service())).absence_message is None
    with pytest.raises(NotPermittedError):
        await holder(visitor_leader)

    await session.execute(text("UPDATE public.assignment_roles SET archived = true WHERE id = 3"))
    assert (await holder(bar_leader)).absence_message is None
    await session.execute(text("UPDATE public.assignment_roles SET archived = false, group_id = 3 WHERE id = 3"))
    assert (await holder(bar_leader)).absence_message is None
    await session.execute(text("UPDATE public.assignment_roles SET group_id = 2 WHERE id = 3"))
    await session.execute(text("DELETE FROM public.role_assignments WHERE role_id = 3"))
    assert (await holder(bar_leader)).absence_message is None
    await service.place_volunteer(place, KARI, personnel)
    replacement = await holder(personnel)
    assert replacement.volunteer_id == KARI
    assert not replacement.absent and replacement.absence_message is None


async def test_numbering_snapshots_the_full_schedule_not_the_remaining_shifts(session) -> None:
    service = _service()
    bar = STJERNESALEN
    await service.save_group_settings(GroupSettings(bar, True, SKJENKE), ADMIN)

    async def add(day, start):
        return await service.save_template(
            Template(None, bar, 1, "Same", day, time(start), time(23), True,
                     [PlaceKind.SKIFTLEDER, PlaceKind.SKJENKER, PlaceKind.SKJENKER]),
            ADMIN,
        )

    evening = await add(0, 17)
    morning = await add(0, 11)
    wed = await add(2, 16)
    assert [t.shift_number for t in await service.list_templates(bar, ADMIN)] == [1, 2, 1]
    await service.number_template(bar, wed.template_id, 2, None, wed.weekday, ADMIN)
    await service.number_template(bar, evening.template_id, 2, None, evening.weekday, ADMIN)
    with pytest.raises(InvalidInputError):
        await service.number_template(bar, morning.template_id, 2, None, morning.weekday, ADMIN)
    with pytest.raises(InvalidInputError):
        await service.number_template(bar, wed.template_id, 3, None, wed.weekday, ADMIN)
    with pytest.raises(NotFoundError):
        await service.number_template(GRONDAHLS, wed.template_id, 3, None, wed.weekday, ADMIN)
    kari = Actor(auth_user_id=uuid4(), volunteer_id=KARI)
    with pytest.raises(NotPermittedError):
        await service.number_template(bar, wed.template_id, 3, 2, wed.weekday, kari)
    await service.generate_shifts(bar, WEEK, FRIDAY, ADMIN)
    await service.number_template(bar, wed.template_id, None, 2, wed.weekday, ADMIN)
    await session.execute(text(
        "UPDATE public.shifts SET cancelled = true WHERE template_id = :id"
    ), {"id": morning.template_id})
    wishes = await service.list_wishes(KARI, WEEK, kari)
    assert [(w.starts_at.day, w.shift_number) for w in wishes] == [(11, 2), (13, 2)]


@pytest.mark.parametrize("cancelled", [False, True])
async def test_overlapping_generation_respects_existing_numbers(session, cancelled) -> None:
    service = _service()
    bar = STJERNESALEN
    await service.save_group_settings(GroupSettings(bar, True, SKJENKE), ADMIN)
    evening = await service.save_template(
        Template(None, bar, 1, "Evening", 0, time(17), time(23), True,
                 [PlaceKind.SKIFTLEDER, PlaceKind.SKJENKER, PlaceKind.SKJENKER]), ADMIN,
    )
    await service.generate_shifts(bar, NEXT_WEEK, NEXT_WEEK, ADMIN)
    await session.execute(text(
        "UPDATE public.shifts SET cancelled = :flag WHERE template_id = :id"
    ), {"flag": cancelled, "id": evening.template_id})
    morning = await service.save_template(
        replace(evening, template_id=None, start_time=time(9), title="Morning"), ADMIN,
    )
    for preview in (True, False):
        with pytest.raises(InvalidInputError) as conflict:
            await service.generate_shifts(bar, WEEK, NEXT_WEEK, ADMIN, dry_run=preview)
        assert conflict.value.field == "shift_number"
        snapshots = await session.execute(text(
            "SELECT shift_number, cancelled FROM public.shifts WHERE group_id = :bar"
        ), {"bar": bar})
        assert snapshots.all() == [(1, cancelled)]

    # An explicit reservation can resolve an automatic reorder on the same weekday.
    await service.number_template(bar, evening.template_id, 1, None, evening.weekday, ADMIN)
    preview = await service.generate_shifts(bar, WEEK, NEXT_WEEK, ADMIN, dry_run=True)
    generated = await service.generate_shifts(bar, WEEK, NEXT_WEEK, ADMIN)
    assert generated == preview
    assert generated.skipped == [(evening.template_id, NEXT_WEEK)]
    assert len(generated.created) == 3
    await service.save_template(replace(morning, weekday=2), ADMIN)
    with pytest.raises(InvalidInputError) as stale:
        await service.number_template(bar, morning.template_id, 2, None, morning.weekday, ADMIN)
    assert stale.value.field == "expected"
    moved = next(t for t in await service.list_templates(bar, ADMIN)
                 if t.template_id == morning.template_id)
    assert moved.weekday == 2 and moved.number_override is None
