from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import (
    delete,
    func,
    insert,
    select,
    update,
)
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.db.repository import SqlAlchemyRepository
from app.domain.admin_accounts.tables import group_admin_memberships
from app.domain.courses.tables import (
    course_completions,
    courses,
    group_course_requirements,
)
from app.domain.courses.tables import course_equivalences as pairs
from app.domain.volunteers.tables import volunteer_records


class CoursesRepository(SqlAlchemyRepository):
    async def managed(self, manager: UUID) -> set[int]:
        return set(
            (
                await self.session.scalars(
                    select(group_admin_memberships.c.group_id).where(
                        group_admin_memberships.c.auth_user_id == manager
                    )
                )
            ).all()
        )

    async def write_requirement(self, course: int, group: int, mode: str) -> bool:
        if not await self.fetch_scalar(
            select(courses.c.id).where(courses.c.id == course).with_for_update()
        ):
            return False
        if mode == "inherit":
            await self.execute(
                delete(group_course_requirements).where(
                    group_course_requirements.c.course_id == course,
                    group_course_requirements.c.group_id == group,
                )
            )
        else:
            stmt = pg_insert(group_course_requirements).values(
                course_id=course, group_id=group, required=mode == "on"
            )
            await self.execute(
                stmt.on_conflict_do_update(
                    index_elements=["course_id", "group_id"],
                    set_={"required": stmt.excluded.required},
                )
            )
        return True

    async def write_pair(self, first: int, second: int, enabled: bool) -> bool:
        ids = await self.session.scalars(
            select(courses.c.id)
            .where(courses.c.id.in_([first, second]))
            .order_by(courses.c.id)
            .with_for_update()
        )
        if len(ids.all()) != 2:
            return False
        if enabled:
            await self.execute(
                pg_insert(pairs)
                .values(first_id=first, second_id=second)
                .on_conflict_do_nothing()
            )
        else:
            await self.execute(
                delete(pairs).where(
                    pairs.c.first_id == first, pairs.c.second_id == second
                )
            )
        return True

    async def set_active(self, course_id: int, active: bool) -> bool:
        return bool(
            await self.fetch_scalar(
                update(courses)
                .where(courses.c.id == course_id)
                .values(is_active=active)
                .returning(courses.c.id)
            )
        )

    async def create_course(self, *, name: str, description: str | None) -> int:
        row = await self.execute_one_mapping(
            insert(courses)
            .values(
                name=name.strip(),
                description=(
                    description.strip() if description and description.strip() else None
                ),
                created_at=datetime.now(UTC),
            )
            .returning(courses.c.id)
        )
        return row["id"]

    async def update_course(
        self, course_id: int, *, name: str, description: str | None
    ) -> bool:
        async def callback(session):
            result = await session.execute(
                update(courses)
                .where(courses.c.id == course_id)
                .values(
                    name=name.strip(),
                    description=(
                        description.strip()
                        if description and description.strip()
                        else None
                    ),
                )
                .returning(courses.c.id)
            )
            row = result.first()
            return row[0] if row is not None else None

        updated_course_id = await callback(self.session)
        return updated_course_id == course_id

    async def delete_course(self, course_id: int) -> bool:
        async def callback(session):
            await session.execute(
                delete(group_course_requirements).where(
                    group_course_requirements.c.course_id == course_id
                )
            )
            result = await session.execute(
                delete(courses).where(courses.c.id == course_id).returning(courses.c.id)
            )
            row = result.first()
            return row[0] if row is not None else None

        deleted_course_id = await callback(self.session)
        return deleted_course_id == course_id

    async def create_course_completion(
        self, *, course_id: int, volunteer_id: int, semester_code: int
    ) -> int:
        row = await self.execute_one_mapping(
            insert(course_completions)
            .values(
                volunteer_id=volunteer_id,
                course_id=course_id,
                completed_semester=semester_code,
            )
            .returning(course_completions.c.id)
        )
        return int(row["id"])

    async def create_course_completions_bulk(
        self, *, course_id: int, volunteer_ids: list[int], semester_code: int
    ) -> int:
        async def callback(session):
            result = await session.execute(
                insert(course_completions).returning(course_completions.c.id),
                [
                    {
                        "volunteer_id": volunteer_id,
                        "course_id": course_id,
                        "completed_semester": semester_code,
                    }
                    for volunteer_id in volunteer_ids
                ],
            )
            return result.scalars().all()

        created_ids = await callback(self.session)
        return len(created_ids)

    async def delete_course_completion(self, completion_id: int) -> None:
        await self.execute(
            delete(course_completions).where(course_completions.c.id == completion_id)
        )

    async def find_completion(self, *, completion_id: int) -> dict | None:
        return await self.fetch_first_mapping(
            select(course_completions.c.id, course_completions.c.course_id)
            .where(course_completions.c.id == completion_id)
            .limit(1)
        )

    async def course_exists(self, course_id: int) -> bool:
        return bool(
            await self.fetch_scalar(
                select(courses.c.id)
                .where(courses.c.id == course_id, courses.c.is_active)
                .with_for_update(read=True)
            )
        )

    async def volunteer_exists(self, volunteer_id: int) -> bool:
        return bool(
            await self.fetch_scalar(
                select(func.count())
                .select_from(volunteer_records)
                .where(volunteer_records.c.id == volunteer_id)
            )
        )

    async def list_existing_volunteer_ids(self, volunteer_ids: list[int]) -> set[int]:
        rows = await self.fetch_all_mappings(
            select(volunteer_records.c.id).where(
                volunteer_records.c.id.in_(volunteer_ids)
            )
        )
        return {int(row["id"]) for row in rows}

    async def course_completion_exists(
        self, *, course_id: int, volunteer_id: int, semester_code: int
    ) -> bool:
        stmt = (
            select(func.count())
            .select_from(course_completions)
            .where(course_completions.c.course_id == course_id)
            .where(course_completions.c.volunteer_id == volunteer_id)
            .where(course_completions.c.completed_semester == semester_code)
        )
        return bool(await self.fetch_scalar(stmt))

    async def list_existing_course_completion_volunteer_ids(
        self, *, course_id: int, volunteer_ids: list[int], semester_code: int
    ) -> set[int]:
        rows = await self.fetch_all_mappings(
            select(course_completions.c.volunteer_id)
            .where(course_completions.c.course_id == course_id)
            .where(course_completions.c.volunteer_id.in_(volunteer_ids))
            .where(course_completions.c.completed_semester == semester_code)
        )
        return {int(row["volunteer_id"]) for row in rows}

    async def get_course_delete_blockers(self, course_id: int) -> list[str]:
        completion_count = await self.fetch_scalar(
            select(func.count())
            .select_from(course_completions)
            .where(course_completions.c.course_id == course_id)
        )
        blockers: list[str] = []
        if completion_count:
            blockers.append("Kurset har fullføringer og kan ikke slettes.")
        return blockers
