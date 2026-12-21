"""Archive through Personal's management forms on isolated PostgreSQL."""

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
    data = {"target_semester": 20271, "volunteer_ids": 10}
    for role, expected in [("", 422), ("11", 409), ("13", 409), ("12", 303)]:
        result = await http.post(TRANSFER, data={**data, "role_ids": role})
        assert result.status_code == expected
        if expected == 409:
            assert (
                result.json()["detail"]
                == "Velg et aktivt verv i gruppen for hver frivillig."
            )
    async with e2e_engine.connect() as conn:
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
    data = {"target_semester": 20271, "volunteer_ids": [10, 10], "role_ids": [12, 12]}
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
