"""Current membership and representation against migrated PostgreSQL."""

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import BoardConfig, DirectoryRole
from app.db.session import reset_request_session, set_request_session
from app.domain.groups.directory import member_directory
from app.domain.groups.service import GroupsService
from app.shared.semester import get_current_semester_code
from tests.e2e.conftest import requires_e2e_database

pytestmark = requires_e2e_database


async def test_group_directory_current_members_and_roles(e2e_engine, clean_database):
    semester = get_current_semester_code()
    async with AsyncSession(e2e_engine) as session:
        await session.execute(
            text("""
            INSERT INTO public.groups (id, slug, name, is_active, active_through_semester, parent_group_id)
            VALUES (1, 'root', 'Root', true, :semester, NULL),
                   (2, 'child', 'Child', true, :semester, 1),
                   (3, 'old', 'Old', false, :semester, 1),
                   (4, 'leaf', 'Leaf', true, :semester, 2)
        """),
            {"semester": semester},
        )
        await session.execute(
            text("""
            INSERT INTO public.assignment_roles (id, name, group_id, penguin_points)
            VALUES (1, 'Treasurer', 1, 2), (2, 'Leader', 2, 2),
                   (3, 'Retired', 3, 1), (4, 'Helper', 4, 1), (5, 'Deputy', 2, 1)
        """)
        )
        await session.execute(
            text("""
            INSERT INTO public.volunteer_records (id, last_name, gender, created_at)
            SELECT id, 'Same', 'U', now() FROM generate_series(10, 13) AS id
        """)
        )
        await session.execute(
            text("""
            INSERT INTO public.role_assignments (volunteer_id, group_id, role_id, semester, contract_signed)
            VALUES (10, 1, 1, :semester, true), (10, 2, 2, :semester, true),
                   (11, 3, 3, :semester, true), (12, 4, 4, :semester, false),
                   (13, 2, 2, :previous, true)
        """),
            {"semester": semester, "previous": semester - 10},
        )
        token = set_request_session(session)
        try:
            groups = GroupsService()
            parent = await groups.get_group_detail(1)
            child = await groups.get_group_detail(2)
        finally:
            reset_request_session(token)
        assert parent.current_member_count == 2
        assert [s.group_id for s in parent.subgroups] == [2, 4]
        assert child.current_member_count == 2
        config = BoardConfig(
            name="Example",
            group_id=1,
            groups=[2],
            semester=semester,
            roles=[DirectoryRole(group_id=i, role_id=i, board_order=i) for i in (1, 2)],
        )
        board = member_directory(parent, config).board.ordered
        assert [p.volunteer_id for p in board] == [10]
        assert [a.role_name for a in board[0].assignments] == ["Treasurer", "Leader"]
        assert member_directory(child, config).sections[0].ordered[0].representative
        config.roles.append(DirectoryRole(group_id=2, role_id=5, board_order=3, expected=1))
        config.roles[1].expected = 2
        directory = member_directory(parent, config)
        assert directory.filled_positions == 2
        assert len(directory.board.people) == 1
        assert directory.vacancies == [("Child · Leader", 1), ("Child · Deputy", 1)]

        # Archiving every role in a child removes vacancies, never the child or its members.
        await session.execute(text("UPDATE assignment_roles SET archived = true WHERE group_id = 2"))
        token = set_request_session(session)
        try:
            parent = await groups.get_group_detail(1)
        finally:
            reset_request_session(token)
        assert [s.group_id for s in parent.subgroups] == [2, 4]
        directory = member_directory(parent, config)
        assert [a.role_name for a in directory.board.ordered[0].assignments] == [
            "Treasurer", "Leader"
        ]
        assert directory.vacancies == []
