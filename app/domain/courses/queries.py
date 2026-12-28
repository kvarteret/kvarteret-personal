from __future__ import annotations

import logging
from time import perf_counter
from uuid import UUID

from sqlalchemy import func, or_, select

from app.db.repository import SqlAlchemyRepository
from app.domain.courses.models import (
    CourseAlternative,
    CourseCompletionItem,
    CourseDetail,
    CourseListItem,
    CourseOverview,
    CourseSummary,
    RequiredGroupItem,
)
from app.domain.courses.repository import CoursesRepository
from app.domain.courses.tables import course_completions, courses
from app.domain.courses.tables import course_equivalences as pairs
from app.domain.courses.tables import group_course_requirements as requirements
from app.domain.groups.tables import groups
from app.domain.role_assignments.tables import role_assignments
from app.domain.volunteers.tables import volunteer_records
from app.observability import log_operation_timing
from app.shared.coercion import coerce_datetime
from app.shared.course_requirements import requirement_source
from app.shared.semester import format_semester_code
from app.shared.text import build_full_name

logger = logging.getLogger("app.performance")


def lineage(group: int, parents: dict[int, int | None]) -> list[int]:
    chain = []
    current: int | None = group
    while current is not None and current in parents and current not in chain:
        chain.append(current)
        current = parents[current]
    return chain


def _required_groups(names, chains, rules, scope=None) -> list[str]:
    return [
        name
        for g, name in names.items()
        if (scope is None or g in scope)
        and rules.get(requirement_source(chains[g], rules), False)
    ]


class CoursesQueries(SqlAlchemyRepository):
    repository: CoursesRepository

    async def group_tree(self):
        return await self.fetch_all_mappings(
            select(
                groups.c.id, groups.c.name, groups.c.parent_group_id, groups.c.is_active
            ).order_by(groups.c.name, groups.c.id)
        )

    async def catalog(self):
        return await self.fetch_all_mappings(
            select(courses).order_by(courses.c.name, courses.c.id)
        )

    async def requirements(self):
        settings: dict[int, dict[int, bool]] = {}
        for row in await self.fetch_all_mappings(select(requirements)):
            settings.setdefault(row["course_id"], {})[row["group_id"]] = row["required"]
        return settings

    async def alternatives(self):
        links: dict[int, set[int]] = {}
        for a, b in await self.session.execute(
            select(pairs.c.first_id, pairs.c.second_id)
        ):
            links.setdefault(a, set()).add(b)
            links.setdefault(b, set()).add(a)
        return links

    async def counts(self, scope: set[int] | None, semester: int):
        c = course_completions.c
        stmt = select(
            c.course_id,
            func.count(c.volunteer_id.distinct()).label("people"),
            func.max(c.completed_semester).label("latest"),
        ).group_by(c.course_id)
        members = None
        if scope is not None:
            r = role_assignments.c
            ids = (
                select(r.volunteer_id)
                .distinct()
                .where(r.group_id.in_(scope), r.semester == semester)
            )
            members = await self.fetch_scalar(
                select(func.count()).select_from(ids.subquery())
            )
            stmt = stmt.where(c.volunteer_id.in_(ids))
        return members, {
            row["course_id"]: row for row in await self.fetch_all_mappings(stmt)
        }

    async def list_courses(
        self,
        query: str | None = None,
        limit: int = 100,
        *,
        include_inactive: bool = False,
    ) -> list[CourseListItem]:
        stmt = (
            select(
                courses.c.id,
                courses.c.name,
                courses.c.description,
                courses.c.created_at,
            )
            .order_by(courses.c.name.asc(), courses.c.id.asc())
            .limit(limit)
        )
        if not include_inactive:
            stmt = stmt.where(courses.c.is_active)
        if query and query.strip():
            pattern = f"%{query.strip()}%"
            stmt = stmt.where(
                or_(courses.c.name.ilike(pattern), courses.c.description.ilike(pattern))
            )
        rows = await self.fetch_all_mappings(stmt)
        return [
            CourseListItem(
                course_id=row["id"],
                name=row["name"],
                description=row["description"],
                created_at=coerce_datetime(row["created_at"]),
            )
            for row in rows
        ]

    async def _course_record(self, course_id: int) -> CourseDetail | None:
        course = await self.fetch_first_mapping(
            select(courses).where(courses.c.id == course_id)
        )
        if not course:
            return None
        recent_completions = (
            select(
                course_completions.c.id,
                course_completions.c.completed_semester,
                volunteer_records.c.id.label("volunteer_id"),
                volunteer_records.c.first_name,
                volunteer_records.c.last_name,
            )
            .select_from(
                course_completions.join(
                    volunteer_records,
                    volunteer_records.c.id == course_completions.c.volunteer_id,
                )
            )
            .where(course_completions.c.course_id == course_id)
            .order_by(
                course_completions.c.completed_semester.desc(),
                course_completions.c.id.desc(),
            )
            .limit(20)
        )
        return CourseDetail(
            course_id=course_id,
            name=course["name"],
            description=course["description"],
            active=course["is_active"],
            created_at=coerce_datetime(course["created_at"]),
            required_groups=[],
            recent_completions=[
                CourseCompletionItem(
                    row["id"],
                    row["volunteer_id"],
                    build_full_name(row["first_name"], row["last_name"]),
                    row["completed_semester"],
                    format_semester_code(row["completed_semester"])
                    or str(row["completed_semester"]),
                )
                for row in await self.fetch_all_mappings(recent_completions)
            ],
            delete_blockers=await self.repository.get_course_delete_blockers(course_id),
        )

    async def overview(self, *, group_id: int | None, semester: int) -> CourseOverview:
        tree = await self.group_tree()
        names = {r["id"]: r["name"] for r in tree}
        parents = {r["id"]: r["parent_group_id"] for r in tree}
        chains = {g: lineage(g, parents) for g in names}
        scope = (
            None if group_id is None else {g for g in names if group_id in chains[g]}
        )
        members, stats = await self.counts(scope, semester)
        settings = await self.requirements()
        links = await self.alternatives()
        catalog = await self.catalog()
        summaries = []
        for row in catalog:
            cid = row["id"]
            rules = settings.get(cid, {})
            counts = stats.get(cid, {})
            required = (
                _required_groups(names, chains, rules, scope)
                if row["is_active"]
                else []
            )
            summaries.append(
                CourseSummary(
                    cid,
                    row["name"],
                    row["description"],
                    row["is_active"],
                    counts.get("people", 0),
                    format_semester_code(counts["latest"]) if counts else None,
                    required,
                    [c["name"] for c in catalog if c["id"] in links.get(cid, set())],
                )
            )
        return CourseOverview(summaries, names, members)

    async def _settings(
        self, detail: CourseDetail, manager: UUID | None, admin: bool
    ) -> None:
        tree = await self.group_tree()
        names = {r["id"]: r["name"] for r in tree}
        parents = {r["id"]: r["parent_group_id"] for r in tree}
        settings = await self.requirements()
        rules = settings.get(detail.course_id, {})
        managed = await self.repository.managed(manager) if manager else set()
        chains = {g: lineage(g, parents) for g in parents}
        affected: dict[int, list[str]] = {}
        for g, chain in chains.items():
            for parent in chain[1:]:
                if g in rules:
                    break
                affected.setdefault(parent, []).append(names[g])
                if parent in rules:
                    break
        for row in tree:
            g = row["id"]
            source = requirement_source(chains[g], rules)
            editable = admin or bool(managed.intersection(chains[g]))
            item = RequiredGroupItem(
                g,
                names[g],
                names.get(source),
                editable,
                g in rules,
                affected.get(g, []),
                parents[g] is not None,
            )
            if source is not None and rules[source]:
                detail.required_groups.append(item)
            elif source == g:
                detail.exceptions.append(item)
            elif editable and row["is_active"]:
                detail.available.append(item)
        links = (await self.alternatives()).get(detail.course_id, set())
        for c in await self.catalog():
            if c["id"] == detail.course_id:
                continue
            target = detail.equivalents if c["id"] in links else detail.candidates
            target.append(
                CourseAlternative(
                    c["id"],
                    c["name"],
                    c["is_active"],
                    _required_groups(names, chains, settings.get(c["id"], {}))
                    if c["is_active"]
                    else [],
                )
            )

    async def get_course_detail(
        self, course_id: int, *, manager: UUID | None = None, admin: bool = False
    ) -> CourseDetail | None:
        started_at = perf_counter()
        try:
            detail = await self._course_record(course_id)
            if detail:
                await self._settings(detail, manager, admin)
            return detail
        finally:
            log_operation_timing(
                logger,
                operation="courses.detail",
                started_at=started_at,
                details={"course_id": course_id},
            )
