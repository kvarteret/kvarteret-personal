"""Revoke the grant between the initial Mine read and the roster read."""

from contextlib import asynccontextmanager
from datetime import timedelta

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.session import reset_request_session, set_request_session
from app.domain.shifts.models import Actor
from tests.e2e.conftest import requires_e2e_database
from tests.e2e.test_leader_shifts_api import places  # noqa: F401
from tests.e2e.test_shifts_service import ADMIN, EVEN, KARI, OLA, SARA, STJERNESALEN, WEEK, _service, at

pytestmark = requires_e2e_database


@asynccontextmanager
async def connection(engine):
    async with AsyncSession(engine) as session, session.begin():
        token = set_request_session(session)
        try:
            yield session
        finally:
            reset_request_session(token)


@pytest.mark.parametrize("another_grant", [False, True])
@pytest.mark.parametrize("change", ["replace", "withdraw"])
async def test_mine_does_not_reveal_a_replacement_or_draft(
    e2e_engine, places, monkeypatch, change, another_grant  # noqa: F811
):
    place = places["skjenker1"]
    actor = Actor(None, volunteer_id=OLA)
    async with connection(e2e_engine) as session:
        await session.execute(text("DELETE FROM public.role_assignments WHERE volunteer_id=11"))
        planner = _service()
        first = await planner.place_volunteer(place, OLA, ADMIN, override=True)
        await planner.publish_week(STJERNESALEN, WEEK, ADMIN)
        expected = []
        if another_grant:
            later = WEEK + timedelta(days=7)
            shift = (await planner.get_week(STJERNESALEN, later, ADMIN)).shifts[0]
            await planner.place_volunteer(shift.places[1].place_id, OLA, ADMIN, override=True)
            await planner.publish_week(STJERNESALEN, later, ADMIN)
            expected.append((shift.shift_id, ()))

    async with connection(e2e_engine):
        reader = _service()
        read = reader.repository.published_team
        changed = False

        async def interleave(*args, **kwargs):
            nonlocal changed
            if not changed:
                changed = True
                async with connection(e2e_engine):
                    writer = _service()
                    if change == "replace":
                        await writer.remove_placement(first.placement.placement_id, ADMIN)
                        await writer.place_volunteer(place, KARI, ADMIN)
                    else:
                        await writer.unpublish_week(STJERNESALEN, WEEK, ADMIN)
                        await writer.place_volunteer(places["skjenker2"], KARI, ADMIN)
            return await read(*args, **kwargs)

        monkeypatch.setattr(reader.repository, "published_team", interleave)
        mine = await reader.list_placements(OLA, actor, include_teammates=True)
        assert changed
        fresh = await reader.list_placements(OLA, actor, include_teammates=True)
        assert [(p.shift_id, p.teammates) for p in fresh] == expected
        assert [(p.shift_id, p.teammates) for p in mine] == expected


@pytest.mark.parametrize("change", ["absence", "withdraw", "shorten", "extend"])
async def test_mine_reads_attendance_and_times_with_new_teammates(
    e2e_engine, places, monkeypatch, change  # noqa: F811
):
    actor = Actor(None, volunteer_id=OLA)
    async with connection(e2e_engine) as session:
        await session.execute(text("DELETE FROM public.role_assignments WHERE volunteer_id=11"))
        planner = _service()
        first = await planner.place_volunteer(places["skjenker1"], OLA, ADMIN, override=True)
        pid = first.placement.placement_id
        await planner.place_volunteer(places["skjenker2"], KARI, ADMIN)
        if change == "extend":
            await planner.set_placement_times(pid, at(15, 21), at(15, 23), ADMIN)
        await planner.publish_week(STJERNESALEN, WEEK, ADMIN)
        if change == "withdraw":
            await planner.report_absence(pid, actor)

    async with connection(e2e_engine):
        reader = _service()
        read = reader.repository.published_team

        async def interleave(*args, **kwargs):
            monkeypatch.setattr(reader.repository, "published_team", read)
            async with connection(e2e_engine):
                writer = _service()
                if change == "absence":
                    await writer.report_absence(pid, actor)
                elif change == "withdraw":
                    await writer.withdraw_absence(pid, actor)
                elif change == "shorten":
                    await writer.set_placement_times(pid, at(15, 21), at(15, 23), ADMIN)
                else:
                    await writer.set_placement_times(pid, None, None, ADMIN)
            async with connection(e2e_engine):
                await _service().place_volunteer(places["skiftleder"], EVEN, ADMIN)
            return await read(*args, **kwargs)

        monkeypatch.setattr(reader.repository, "published_team", interleave)
        inflight, = await reader.list_placements(OLA, actor, include_teammates=True)
        fresh, = await reader.list_placements(OLA, actor, include_teammates=True)
        assert inflight == fresh
        assert inflight.placement_id == pid
        assert inflight.teammates == ("Kari B", "Even M")
        assert inflight.absent == (change == "absence")
        assert inflight.arrives_at == (at(15, 21) if change == "shorten" else None)
        assert inflight.leaves_at == (at(15, 23) if change == "shorten" else None)


@pytest.mark.parametrize("viewer", [EVEN, SARA])
@pytest.mark.parametrize("change", ["absence", "remove", "end"])
async def test_training_partners_follow_published_roster(
    e2e_engine, places, monkeypatch, viewer, change  # noqa: F811
):
    from tests.e2e import test_shifts_service as clock

    actor = Actor(None, volunteer_id=viewer)
    partner = SARA if viewer == EVEN else EVEN
    async with connection(e2e_engine) as db:
        await db.execute(text(
            "INSERT INTO public.volunteer_qualifications (volunteer_id,group_id,place_kind,status) "
            "VALUES (12,1,'skjenker','approved')"
        ))
        writer = _service()
        ids = {}
        for vid, key in [(EVEN, "skiftleder"), (SARA, "skjenker1"), (KARI, "skjenker2")]:
            result = await writer.place_volunteer(places[key], vid, ADMIN, override=True)
            ids[vid] = result.placement.placement_id
        if change == "end":
            await writer.set_placement_times(ids[partner], None, at(15, 23), ADMIN)
        await writer.publish_week(STJERNESALEN, WEEK, ADMIN)

    monkeypatch.setattr(clock, "NOW", at(15, 22, 59))
    async with connection(e2e_engine):
        reader = _service()
        before, = await reader.list_placements(viewer, actor, include_teammates=True)
        person, = before.training.people
        read = reader.repository.published_team

        async def interleave(*args, **kwargs):
            monkeypatch.setattr(reader.repository, "published_team", read)
            async with connection(e2e_engine):
                if change == "absence":
                    await _service().report_absence(ids[partner], Actor(None, volunteer_id=partner))
                else:
                    await _service().remove_placement(ids[partner], ADMIN)
            return await read(*args, **kwargs)

        if change == "end":
            assert person.expires_at == at(15, 23)
            monkeypatch.setattr(clock, "NOW", at(15, 23))
        else:
            monkeypatch.setattr(reader.repository, "published_team", interleave)
        inflight, = await reader.list_placements(viewer, actor, include_teammates=True)
        fresh, = await reader.list_placements(viewer, actor, include_teammates=True)
        assert inflight == fresh
        assert inflight.teammates == ("Kari B",)
        if viewer == EVEN:
            assert inflight.training is None
        else:
            assert inflight.training.people == ()


@pytest.mark.parametrize("viewer", [EVEN, SARA])
@pytest.mark.parametrize("change", ["add", "replace", "opt_out"])
async def test_training_eligibility_is_read_with_the_roster(
    e2e_engine, places, monkeypatch, viewer, change  # noqa: F811
):
    actor = Actor(None, volunteer_id=viewer)
    partner = SARA if viewer == EVEN else EVEN
    keys = {EVEN: "skiftleder", SARA: "skjenker1"}
    vacancy = places[keys[partner]]
    async with connection(e2e_engine) as db:
        await db.execute(text(
            "INSERT INTO public.volunteer_qualifications (volunteer_id,group_id,place_kind,status) "
            "VALUES (12,1,'skjenker','approved')"
        ))
        writer = _service()
        await writer.place_volunteer(places[keys[viewer]], viewer, ADMIN, override=True)
        await writer.place_volunteer(places["skjenker2"], KARI, ADMIN)
        if change == "replace":
            # A namesake in the same role leaves early. Their replacement stays.
            if viewer == EVEN:
                await db.execute(text(
                    "UPDATE public.volunteer_qualifications SET status='in_training' WHERE volunteer_id=11"
                ))
            else:
                await db.execute(text(
                    "INSERT INTO public.volunteer_qualifications (volunteer_id,group_id,place_kind,status) "
                    "VALUES (11,2,'skiftleder','approved')"
                ))
            await db.execute(text(
                "UPDATE public.volunteer_records old SET first_name=v.first_name,last_name=v.last_name "
                "FROM public.volunteer_records v WHERE old.id=11 AND v.id=:partner"
            ), {"partner": partner})
            old = await writer.place_volunteer(vacancy, OLA, ADMIN, override=True)
            await writer.set_placement_times(old.placement.placement_id, None, at(15, 23), ADMIN)
        elif change == "opt_out":
            await writer.place_volunteer(vacancy, partner, ADMIN, override=True)
        await writer.publish_week(STJERNESALEN, WEEK, ADMIN)

    async with connection(e2e_engine):
        reader = _service()
        before, = await reader.list_placements(viewer, actor, include_teammates=True)
        if change == "replace":
            assert before.training.people[0].expires_at == at(15, 23)
        read = reader.repository.published_team

        async def interleave(*args, **kwargs):
            monkeypatch.setattr(reader.repository, "published_team", read)
            async with connection(e2e_engine) as db:
                if change == "opt_out":
                    await db.execute(text(
                        "UPDATE public.volunteer_qualifications SET takes_trainees=false "
                        "WHERE volunteer_id=12 AND place_kind='skjenker'"
                    ))
                else:
                    writer = _service()
                    if change == "replace":
                        await writer.remove_placement(old.placement.placement_id, ADMIN)
                    await writer.place_volunteer(vacancy, partner, ADMIN, override=True)
            return await read(*args, **kwargs)

        monkeypatch.setattr(reader.repository, "published_team", interleave)
        inflight, = await reader.list_placements(viewer, actor, include_teammates=True)
        fresh, = await reader.list_placements(viewer, actor, include_teammates=True)
        assert inflight == fresh
        assert inflight.teammate_ids == (KARI, partner)
        if change != "opt_out":
            person, = inflight.training.people
            assert person.name == ("Sara H" if viewer == EVEN else "Even M")
            assert person.expires_at is None
        elif viewer == EVEN:
            assert inflight.training is None
        else:
            assert inflight.training.people == ()
