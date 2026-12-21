"""Archive through Personal's management forms on isolated PostgreSQL."""

import asyncio
import re

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.roles import UserRole
from app.db.session import reset_request_session, set_request_session
from app.domain.agent_chat.repository import AgentChatRepository
from app.domain.groups.service import GroupsService, GroupRoleDeleteBlockedError
from app.domain.volunteer_applications.models import UnavailableApplicationRoleError
from app.domain.volunteer_applications.repository import VolunteerApplicationsRepository
from app.main import create_app
from tests.e2e.conftest import requires_e2e_database
from tests.support.helpers import make_authenticated_user, override_authenticated_user

pytestmark = requires_e2e_database

ROLE = "/groups/1/roles/11"
CHANGE = ROLE + "/availability"
TRANSFER = "/groups/1/semester-transfer"


@pytest_asyncio.fixture
async def client(e2e_engine, clean_database):
    async with e2e_engine.begin() as conn:
        await conn.execute(
            text("""
            INSERT INTO groups (id, slug, name, is_active, active_through_semester)
            VALUES (1, 'bar', 'Bar', true, 20271), (2, 'other', 'Other', true, 20271)
        """)
        )
        await conn.execute(
            text("""
            INSERT INTO assignment_roles (id, group_id, name, penguin_points)
            VALUES (11, 1, 'Skiftleder', 4), (12, 1, 'Barista', 2), (13, 2, 'Other', 1)
        """)
        )
        await conn.execute(
            text("""
            INSERT INTO volunteer_records (id, last_name, gender, created_at)
            VALUES (10, 'Test', 'U', now()), (20, 'Example', 'U', now())
        """)
        )
        await conn.execute(
            text("""
            INSERT INTO role_assignments (group_id, volunteer_id, role_id, semester, contract_signed)
            VALUES (1, 10, 11, 20262, true), (1, 10, 11, 20261, true)
        """)
        )
        await conn.execute(
            text("""
            INSERT INTO volunteer_qualifications (volunteer_id, group_id, place_kind, status)
            VALUES (10, 1, 'skiftleder', 'approved')
        """)
        )
    app = create_app()
    user = make_authenticated_user(UserRole.GROUP_ADMIN)
    override_authenticated_user(app, user)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as http:
            yield http, user
    finally:
        await app.state.container.database_runtime_manager.aclose()


async def test_archived_assignment_requires_explicit_replacement(client, e2e_engine):
    http, _ = client
    async with e2e_engine.connect() as conn:
        history = await conn.scalar(text("SELECT id FROM role_assignments WHERE semester = 20262"))
    url = f"/volunteers/10/role-assignments/panel?edit_assignment_id={history}"
    before = (await http.get(url)).text
    assert 'value="11" selected>Skiftleder' in before
    assert (await http.post(CHANGE, data={"action": "archive"})).status_code == 303
    after = (await http.get(url)).text
    edit = after.split(f'id="volunteer-role-assignment-edit-form-fields-{history}"', 1)[1]
    choices = edit.split('name="role_id"', 1)[1].split("</select>", 1)[0]
    assert 'value="12"' in choices and 'value="11"' not in choices
    assert 'value="" selected disabled' in choices


async def test_archive_used_role_and_restore_once(client, e2e_engine):
    http, user = client
    user.role = UserRole.VIEWER
    assert (await http.post(CHANGE, data={"action": "archive"})).status_code == 403
    user.role = UserRole.GROUP_ADMIN
    wrong = "/groups/2/roles/11/availability"
    assert (await http.post(wrong, data={"action": "archive"})).status_code == 409
    assert (await http.post(CHANGE, data={"action": "archive"})).status_code == 303
    page = (await http.get("/groups/1")).text
    assert "Arkiverte verv" in page and "Gjenopprett" in page
    assert 'value="11">Skiftleder' not in page
    assert 'value="12">Barista' in page
    choices = await http.get(
        "/volunteers/20/role-assignments/role-field?group_id=1&role_id=11"
    )
    assert "Barista" in choices.text and "Skiftleder" not in choices.text
    assert "Skiftleder" in (await http.get("/groups/1/history")).text
    assert (await http.delete(ROLE)).status_code == 400
    assert (
        await http.patch(ROLE, data={"role_name": "Changed", "pingvin_points": 0})
    ).status_code == 404
    stale = {"volunteer_ids": 20, "role_id": 11, "year": 2027, "term": 1}
    response = await http.post("/groups/1/role-assignments", data=stale)
    assert "aktivt" in response.headers["location"]
    async with e2e_engine.connect() as conn:
        assert (
            await conn.execute(
                text("""
            SELECT semester, penguin_points, contract_signed FROM role_assignments a
            JOIN assignment_roles r ON r.id = a.role_id ORDER BY semester
        """)
            )
        ).all() == [(20261, 4, True), (20262, 4, True)]
        assert (
            await conn.execute(
                text("""
            SELECT volunteer_id, place_kind, status FROM volunteer_qualifications
        """)
            )
        ).all() == [(10, "skiftleder", "approved")]
    user.role = UserRole.VIEWER
    assert (await http.post(CHANGE, data={"action": "restore"})).status_code == 403
    user.role = UserRole.ADMIN
    assert (await http.post(CHANGE, data={"action": "restore"})).status_code == 303
    assert (await http.post(CHANGE, data={"action": "restore"})).status_code == 409
    assert (await http.get("/groups/1")).text.count('value="11">Skiftleder') == 1
    async with e2e_engine.connect() as conn:
        assert (
            await conn.execute(
                text("""
            SELECT event_type, subject_id, actor_user_account_id FROM domain_events
            WHERE subject_type = 'group_role' ORDER BY id
        """)
            )
        ).all() == [("group_role_archived", 11, 5), ("group_role_restored", 11, 5)]


async def test_transfer_requires_explicit_active_replacement(client, e2e_engine):
    http, _ = client
    assert (await http.post(CHANGE, data={"action": "archive"})).status_code == 303
    preview = (
        await http.get(TRANSFER + "?source_semester=20262&target_semester=20271")
    ).text
    assert 'name="role_ids" required' in preview and "Skiftleder" in preview
    assert '<option value="">Velg aktivt verv' in preview
    assert '<option value="12">Barista' in preview
    assert 'value="11"' not in preview and 'value="13"' not in preview
    assert 'name="source_semester" type="hidden" value="20262"' in preview
    data = {
        "source_semester": 20262,
        "source_rows": re.findall(r'name="source_rows" type="hidden" value="([^"]+)"', preview),
        "target_semester": 20271,
        "volunteer_ids": 10,
    }
    async with e2e_engine.begin() as conn:
        await conn.execute(text("""
            INSERT INTO volunteer_qualifications (volunteer_id, group_id, place_kind, status)
            VALUES (10, 1, 'skjenker', 'approved')
        """))
    assert (await http.post(TRANSFER, data=data)).status_code == 422
    for role, expected in [("", 422), ("11", 409), ("13", 409), ("999", 409), ("12", 303), ("12", 303)]:
        result = await http.post(TRANSFER, data={**data, "role_ids": role})
        assert result.status_code == expected
        if expected == 409:
            assert (
                result.json()["detail"]
                == "Velg et aktivt verv i gruppen for hver frivillig."
            )
    async with e2e_engine.connect() as conn:
        assert (await conn.execute(text("""
            SELECT place_kind, status FROM volunteer_qualifications ORDER BY place_kind
        """))).all() == [("skiftleder", "approved"), ("skjenker", "approved")]
        assert (
            await conn.execute(
                text("""
            SELECT volunteer_id, semester, role_id FROM role_assignments ORDER BY semester
        """)
            )
        ).all() == [(10, 20261, 11), (10, 20262, 11), (10, 20271, 12)]


async def test_retired_role_unavailable_for_onboarding_and_proposals(
    client, e2e_engine
):
    http, _ = client
    assert (await http.post(CHANGE, data={"action": "archive"})).status_code == 303
    async with AsyncSession(e2e_engine) as session:
        token = set_request_session(session)
        try:
            applications = VolunteerApplicationsRepository()
            assert not await applications.role_matches_group(group_id=1, role_id=11)
            assert await applications.role_matches_group(group_id=1, role_id=12)
            assert (
                await applications.find_public_prospect_role_id(
                    group_id=1, role_name="Skiftleder"
                )
                is None
            )
            assert await AgentChatRepository().group_and_role_names(1, 11) is None
        finally:
            reset_request_session(token)
    unused = "/groups/1/roles/12"
    assert (
        await http.post(unused + "/availability", data={"action": "archive"})
    ).status_code == 303
    assert (await http.delete(unused)).status_code == 303


async def test_replacing_with_another_carried_role_does_not_duplicate_it(
    client, e2e_engine
):
    http, _ = client
    async with e2e_engine.begin() as conn:
        await conn.execute(
            text("""
            INSERT INTO role_assignments (group_id, volunteer_id, role_id, semester, contract_signed)
            VALUES (1, 10, 12, 20262, true)
        """)
        )
    assert (await http.post(CHANGE, data={"action": "archive"})).status_code == 303
    preview = (await http.get(TRANSFER + "?source_semester=20262&target_semester=20271")).text
    data = {
        "source_semester": 20262,
        "source_rows": re.findall(r'name="source_rows" type="hidden" value="([^"]+)"', preview),
        "target_semester": 20271,
        "volunteer_ids": [10, 10],
        "role_ids": [12, 12],
    }
    invalid = {**data, "role_ids": [12, 13]}
    assert (await http.post(TRANSFER, data=invalid)).status_code == 409
    async with e2e_engine.connect() as conn:
        assert not await conn.scalar(text("SELECT count(*) FROM role_assignments WHERE semester = 20271"))
    assert (await http.post(TRANSFER, data=data)).status_code == 303
    async with e2e_engine.connect() as conn:
        assert (
            await conn.execute(
                text("""
            SELECT volunteer_id, role_id FROM role_assignments WHERE semester = 20271
        """)
            )
        ).all() == [(10, 12)]


async def test_invitation_alone_blocks_active_and_archived_role_deletion(
    client, e2e_engine
):
    http, _ = client
    async with e2e_engine.begin() as conn:
        await conn.execute(
            text("""
            INSERT INTO volunteer_application_invites
                (token, email, source, status, initial_group_id, initial_role_id, trial_shift_attended)
            VALUES ('synthetic', 'test@example.test', 'invite', 'new', 1, 12, false),
                   ('other', 'other@example.test', 'invite', 'new', 2, 13, false)
        """)
        )
    role = "/groups/1/roles/12"
    for archived in (False, True):
        if archived:
            assert (
                await http.post(role + "/availability", data={"action": "archive"})
            ).status_code == 303
        result = await http.delete(role)
        assert result.status_code == 400
        assert "invitasjon" in result.json()["detail"]
        page = (await http.get("/groups/1")).text
        assert 'disabled title="Vervet er brukt i en invitasjon' in page
    assert (await http.delete("/groups/2")).status_code == 400
    async with e2e_engine.connect() as conn:
        assert (
            await conn.scalar(
                text("""
            SELECT count(*) FROM volunteer_application_invites i
            JOIN assignment_roles r ON r.id = i.initial_role_id WHERE i.status = 'new'
        """)
            )
            == 2
        )


async def test_stale_trial_and_assignment_return_localized_errors(client, e2e_engine):
    http, _ = client
    async with e2e_engine.begin() as conn:
        invite_id = await conn.scalar(
            text("""
            INSERT INTO volunteer_application_invites
                (token, email, source, status, initial_group_id, initial_role_id, trial_shift_attended)
            VALUES ('trial', 'trial@example.test', 'invite', 'contacted', 1, 12, false) RETURNING id
        """)
        )
        await conn.execute(
            text("UPDATE assignment_roles SET name = NULL WHERE id = 12")
        )
    assert (await http.post(CHANGE, data={"action": "archive"})).status_code == 303
    assert "Verv 12" in (await http.get(TRANSFER + "?source_semester=20262")).text
    assert (
        await http.post("/groups/1/roles/12/availability", data={"action": "archive"})
    ).status_code == 303
    trial = await http.post(f"/volunteer-applications/{invite_id}/trial")
    assert trial.status_code == 400
    assert trial.json()["detail"] == "Velg et aktivt verv før prøvetiden starter."
    result = await http.post(
        "/volunteers/20/role-assignments",
        data={
            "group_id": 1,
            "role_id": 12,
            "year": 2027,
            "term": 1,
        },
    )
    assert result.status_code == 400
    assert result.json()["detail"] == "Velg et aktivt verv i den valgte gruppen."


@pytest.mark.parametrize("invite_first", [True, False])
async def test_invitation_and_deletion_serialize(client, e2e_engine, invite_first):
    async def invite():
        return await VolunteerApplicationsRepository().create_volunteer_application_invitation(
            email="race@example.test",
            token="race",
            initial_group_id=1,
            initial_role_id=12,
        )

    async def delete():
        return await GroupsService().delete_group_role(1, 12)

    first, second = (invite, delete) if invite_first else (delete, invite)
    async with (
        AsyncSession(e2e_engine) as winner,
        AsyncSession(e2e_engine) as contender,
    ):
        token = set_request_session(winner)
        try:
            assert await first()
        finally:
            reset_request_session(token)
        token = set_request_session(contender)
        try:
            # Force a bounded wait on the winner, then retry after its commit.
            await contender.execute(text("SET LOCAL lock_timeout = '250ms'"))
            with pytest.raises(DBAPIError) as locked:
                await second()
            assert locked.value.orig.sqlstate == "55P03"
            await contender.rollback()
            await winner.commit()
            if invite_first:
                with pytest.raises(GroupRoleDeleteBlockedError):
                    await second()
            else:
                with pytest.raises(
                    UnavailableApplicationRoleError, match="role 12 .*group 1"
                ):
                    await second()
        finally:
            reset_request_session(token)


async def test_transfer_rechecks_full_source_before_writing(client, e2e_engine):
    http, user = client
    preview = await http.get(TRANSFER + "?source_semester=20262&target_semester=20271")
    assert preview.status_code == 200
    async with e2e_engine.connect() as conn:
        history = await conn.scalar(text("SELECT id FROM role_assignments WHERE semester = 20262"))
    data = {
        "source_semester": 20262,
        "target_semester": 20271,
        "volunteer_ids": 10,
        "source_rows": f"{history}:11",
        "role_ids": 11,
    }
    user.role = UserRole.VIEWER
    assert (await http.post(TRANSFER, data=data)).status_code == 403
    user.role = UserRole.GROUP_ADMIN
    outsider = {**data, "volunteer_ids": 20}
    assert (await http.post(TRANSFER, data=outsider)).status_code == 409
    assert (await http.post(TRANSFER, data={**data, "role_ids": 12})).status_code == 409
    async with e2e_engine.begin() as conn:
        await conn.execute(text("""
            INSERT INTO role_assignments (group_id, volunteer_id, role_id, semester, contract_signed)
            VALUES (1, 20, 12, 20262, true)
        """))
    assert (await http.post(TRANSFER, data=data)).status_code == 409
    async with e2e_engine.begin() as conn:
        await conn.execute(text("DELETE FROM role_assignments WHERE volunteer_id = 10 AND semester = 20262"))
    assert (await http.post(TRANSFER, data=data)).status_code == 409
    async with e2e_engine.connect() as conn:
        assert not await conn.scalar(text("SELECT count(*) FROM role_assignments WHERE semester = 20271"))


async def test_missing_source_role_still_requires_a_choice(client, e2e_engine):
    http, _ = client
    async with e2e_engine.begin() as conn:
        await conn.execute(text("UPDATE role_assignments SET role_id = NULL WHERE semester = 20262"))
    preview = (await http.get(TRANSFER + "?source_semester=20262&target_semester=20271")).text
    assert 'name="role_ids" required' in preview
    data = {
        "source_semester": 20262,
        "source_rows": re.findall(r'name="source_rows" type="hidden" value="([^"]+)"', preview),
        "target_semester": 20271,
        "volunteer_ids": 10,
    }
    assert (await http.post(TRANSFER, data=data)).status_code == 422
    assert (await http.post(TRANSFER, data={**data, "role_ids": 12})).status_code == 303


async def _transfer_form(http, roles):
    preview = (await http.get(TRANSFER + "?source_semester=20262&target_semester=20271")).text
    return preview, {
        "source_semester": 20262,
        "target_semester": 20271,
        "source_rows": re.findall(r'name="source_rows" type="hidden" value="([^"]+)"', preview),
        "volunteer_ids": re.findall(r'name="volunteer_ids" type="hidden" value="(\d+)"', preview),
        "role_ids": roles,
    }


async def _transfer_state(engine):
    async with engine.connect() as conn:
        targets = (await conn.execute(text("""
            SELECT volunteer_id, role_id, contract_signed FROM role_assignments
            WHERE semester = 20271 ORDER BY volunteer_id, role_id
        """))).all()
        events = (await conn.execute(text("""
            SELECT actor_user_account_id, subject_type, subject_id, payload FROM domain_events
            WHERE event_type = 'group_semester_transferred'
        """))).all()
        return targets, events


@pytest.mark.parametrize("existing", [11, 12])
async def test_conflict_preserves_signed_target_and_refuses_whole_batch(client, e2e_engine, existing):
    http, _ = client
    async with e2e_engine.begin() as conn:
        await conn.execute(text("""
            INSERT INTO role_assignments (group_id, volunteer_id, role_id, semester, contract_signed)
            VALUES (1, 20, 12, 20262, true), (1, 10, 12, 20262, true),
                   (1, 10, :existing, 20271, true)
        """), {"existing": existing})
        await conn.execute(text("""
            INSERT INTO assignment_roles (id, group_id, name, penguin_points)
            VALUES (14, 1, 'Second', 1)
        """))
    assert (await http.post(CHANGE, data={"action": "archive"})).status_code == 303
    # Example sorts before Test. Test carries both the archived role and Barista.
    preview, data = await _transfer_form(http, [12, 14, 12])
    result = await http.post(TRANSFER, data=data)
    assert result.status_code == 409
    assert "målsemesteret" in result.json()["detail"]
    assert "målsemesteret" in preview and '<option value="14" disabled' in preview
    assert await _transfer_state(e2e_engine) == ([(10, existing, True)], [])
    if existing == 11:
        assert "Konflikt i målsemesteret" in preview
    else:
        assert "Bare eksisterende aktive verv" in preview
        # The matching signed assignment stays untouched. Only Example is inserted.
        data["role_ids"] = [12, 12, 12]
        assert (await http.post(TRANSFER, data=data)).status_code == 303
        targets, events = await _transfer_state(e2e_engine)
        assert targets == [(10, 12, True), (20, 12, False)]
        assert len(events) == 1 and events[0].payload["inserted_count"] == 1


@pytest.mark.parametrize("second", [12, 14])
async def test_transfer_race_and_event(client, e2e_engine, second):
    http, user = client
    async with e2e_engine.begin() as conn:
        await conn.execute(text("""
            INSERT INTO assignment_roles (id, group_id, name, penguin_points)
            VALUES (14, 1, 'Second', 1)
        """))
    assert (await http.post(CHANGE, data={"action": "archive"})).status_code == 303
    _, data = await _transfer_form(http, [12])
    for semester in (20261, 20262, 20263):
        assert (await http.post(TRANSFER, data={**data, "target_semester": semester})).status_code == 409
    responses = await asyncio.gather(
        http.post(TRANSFER, data=data), http.post(TRANSFER, data={**data, "role_ids": [second]})
    )
    assert sorted(r.status_code for r in responses) == [303, 303 if second == 12 else 409]
    winner = 12 if responses[0].status_code == 303 else second
    assert (await http.post(TRANSFER, data={**data, "role_ids": [winner]})).status_code == 303
    targets, events = await _transfer_state(e2e_engine)
    assert targets == [(10, winner, False)]
    assert events == [(user.user_account_id, "group", 1, {
        "previous_state": "unassigned",
        "source_semester": 20262, "target_semester": 20271, "inserted_count": 1,
    })]


async def test_transfer_rolls_back_when_event_fails(client, e2e_engine, monkeypatch):
    http, _ = client
    _, data = await _transfer_form(http, [11])
    execute = AsyncSession.execute

    async def refuse_event(session, statement, *args, **kwargs):
        if getattr(getattr(statement, "table", None), "name", None) == "domain_events":
            assert await session.scalar(text("SELECT count(*) FROM role_assignments WHERE semester = 20271")) == 1
            raise RuntimeError("transfer event refused")
        return await execute(session, statement, *args, **kwargs)

    monkeypatch.setattr(AsyncSession, "execute", refuse_event)
    with pytest.raises(RuntimeError, match="transfer event refused"):
        await http.post(TRANSFER, data=data)
    assert await _transfer_state(e2e_engine) == ([], [])
