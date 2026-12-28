from __future__ import annotations

from typing import Protocol
from uuid import UUID

from app.domain.courses.errors import (
    CourseRequirementAccessDeniedError,
    InvalidCourseRequirementModeError,
    CourseCompletionNotFoundError,
    CourseDeleteBlockedError,
    DuplicateCourseCompletionError,
    InvalidCourseCompletionError,
)
from app.domain.courses.models import (
    CourseCompletionItem,
    CourseDetail,
    CourseListItem,
    CourseOverview,
    RequiredGroupItem,
)
from app.domain.courses.queries import CoursesQueries, lineage
from app.domain.courses.repository import CoursesRepository
from app.shared.semester import format_semester_code

# Re-export for backward compatibility with existing imports
__all__ = [
    "CourseCompletionItem",
    "CourseCompletionNotFoundError",
    "CourseDeleteBlockedError",
    "CourseDetail",
    "CourseListItem",
    "CoursesService",
    "CoursesServiceProtocol",
    "DuplicateCourseCompletionError",
    "InvalidCourseCompletionError",
    "RequiredGroupItem",
]


class CoursesServiceProtocol(Protocol):
    async def overview(
        self, *, group_id: int | None, semester: int
    ) -> CourseOverview: ...
    async def set_active(self, course_id: int, active: bool) -> bool: ...
    async def set_equivalence(
        self, course_id: int, other: int, enabled: bool
    ) -> bool: ...
    async def set_requirement(
        self,
        course_id: int,
        group: int,
        mode: str,
        *,
        manager: UUID | None,
        admin: bool = False,
    ) -> bool: ...
    async def list_courses(
        self,
        query: str | None = None,
        limit: int = 100,
        *,
        include_inactive: bool = False,
    ) -> list[CourseListItem]: ...
    async def get_course_detail(
        self, course_id: int, *, manager: UUID | None = None, admin: bool = False
    ) -> CourseDetail | None: ...
    async def create_course(self, *, name: str, description: str | None) -> int: ...
    async def update_course(
        self, course_id: int, *, name: str, description: str | None
    ) -> bool: ...
    async def delete_course(self, course_id: int) -> bool: ...
    async def create_course_completion(
        self, *, course_id: int, volunteer_id: int, year: int, term: int
    ) -> int: ...
    async def create_course_completions(
        self,
        *,
        course_id: int,
        volunteer_ids: list[int],
        year: int,
        term: int,
    ) -> int: ...
    async def delete_course_completion(
        self, *, course_id: int, completion_id: int
    ) -> None: ...


class CoursesService(CoursesQueries):
    async def set_equivalence(self, course_id: int, other: int, enabled: bool) -> bool:
        if course_id == other:
            return False
        return await self.repository.write_pair(*sorted((course_id, other)), enabled)

    async def set_requirement(
        self,
        course_id: int,
        group: int,
        mode: str,
        *,
        manager: UUID | None,
        admin: bool = False,
    ) -> bool:
        if mode not in {"inherit", "on", "off"}:
            raise InvalidCourseRequirementModeError(course_id, group, mode)
        parents = {r["id"]: r["parent_group_id"] for r in await self.group_tree()}
        if group not in parents:
            return False
        if not admin and (
            manager is None
            or not set(lineage(group, parents)) & await self.repository.managed(manager)
        ):
            raise CourseRequirementAccessDeniedError(course_id, group)
        return await self.repository.write_requirement(course_id, group, mode)

    async def set_active(self, course_id: int, active: bool) -> bool:
        return await self.repository.set_active(course_id, active)

    def __init__(self, repository: CoursesRepository) -> None:
        self.repository = repository

    async def create_course(self, *, name: str, description: str | None) -> int:
        return await self.repository.create_course(name=name, description=description)

    async def update_course(
        self, course_id: int, *, name: str, description: str | None
    ) -> bool:
        return await self.repository.update_course(
            course_id, name=name, description=description
        )

    async def delete_course(self, course_id: int) -> bool:
        blockers = await self.repository.get_course_delete_blockers(course_id)
        if blockers:
            raise CourseDeleteBlockedError(blockers)
        return await self.repository.delete_course(course_id)

    async def create_course_completion(
        self, *, course_id: int, volunteer_id: int, year: int, term: int
    ) -> int:
        semester_code = _build_semester_code(year=year, term=term)
        if not await self.repository.course_exists(course_id):
            raise InvalidCourseCompletionError("Selected course was not found.")
        if not await self.repository.volunteer_exists(volunteer_id):
            raise InvalidCourseCompletionError("Selected volunteer was not found.")
        if await self.repository.course_completion_exists(
            course_id=course_id,
            volunteer_id=volunteer_id,
            semester_code=semester_code,
        ):
            raise DuplicateCourseCompletionError(
                "Dette kurset er allerede registrert for valgt semester."
            )
        return await self.repository.create_course_completion(
            course_id=course_id,
            volunteer_id=volunteer_id,
            semester_code=semester_code,
        )

    async def create_course_completions(
        self,
        *,
        course_id: int,
        volunteer_ids: list[int],
        year: int,
        term: int,
    ) -> int:
        semester_code = _build_semester_code(year=year, term=term)
        normalized_volunteer_ids = [int(vid) for vid in volunteer_ids]
        if not normalized_volunteer_ids:
            raise InvalidCourseCompletionError("Velg minst én frivillig.")
        if len(set(normalized_volunteer_ids)) != len(normalized_volunteer_ids):
            raise InvalidCourseCompletionError(
                "Den samme frivillige kan ikke velges flere ganger."
            )
        if not await self.repository.course_exists(course_id):
            raise InvalidCourseCompletionError("Selected course was not found.")
        existing_ids = await self.repository.list_existing_volunteer_ids(
            normalized_volunteer_ids
        )
        missing = [vid for vid in normalized_volunteer_ids if vid not in existing_ids]
        if missing:
            raise InvalidCourseCompletionError("Selected volunteer was not found.")
        dupes = await self.repository.list_existing_course_completion_volunteer_ids(
            course_id=course_id,
            volunteer_ids=normalized_volunteer_ids,
            semester_code=semester_code,
        )
        if dupes:
            raise DuplicateCourseCompletionError(
                "Dette kurset er allerede registrert for valgt semester."
            )
        return await self.repository.create_course_completions_bulk(
            course_id=course_id,
            volunteer_ids=normalized_volunteer_ids,
            semester_code=semester_code,
        )

    async def delete_course_completion(
        self, *, course_id: int, completion_id: int
    ) -> None:
        row = await self.repository.find_completion(completion_id=completion_id)
        if not row or row["course_id"] != course_id:
            raise CourseCompletionNotFoundError(
                f"Course completion {completion_id} was not found."
            )
        await self.repository.delete_course_completion(completion_id)


def _build_semester_code(*, year: int, term: int) -> int:
    if year < 1900 or year > 3000:
        raise InvalidCourseCompletionError("Year must be between 1900 and 3000.")
    if term not in {1, 2}:
        raise InvalidCourseCompletionError("Semester must be Vår or Høst.")
    semester_code = year * 10 + term
    if not format_semester_code(semester_code):
        raise InvalidCourseCompletionError("Unsupported semester code.")
    return semester_code
