from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime

from sqlalchemy import func, insert, select

from app.db.repository import SqlAlchemyRepository
from app.domain.groups.tables import groups
from app.domain.role_assignments.tables import assignment_roles, role_assignments
from app.domain.audit.tables import domain_events
from app.domain.volunteers.tables import volunteer_records
from app.shared.semester import (
    format_semester_code,
    get_current_semester_code,
    get_next_semester_code,
)


class SemesterTransferError(RuntimeError):
    pass


class InvalidTransferSourceError(SemesterTransferError):
    pass


class TransferTargetConflictError(SemesterTransferError):
    pass


class InvalidTransferRoleError(SemesterTransferError):
    pass


class SemesterTransferGroupNotFoundError(SemesterTransferError):
    pass


@dataclass(slots=True)
class SemesterTransferCandidate:
    volunteer_id: int
    volunteer_name: str
    role_id: int | None
    role_name: str | None
    contract_signed: bool
    source_history_id: int
    archived: bool = False
    target_roles: set[int | None] = field(default_factory=set)


@dataclass(slots=True)
class SemesterTransferPreview:
    group_id: int
    group_name: str
    source_semester: int
    source_semester_label: str | None
    target_semester: int
    target_semester_label: str | None
    candidates: list[SemesterTransferCandidate]
    replacements: list[tuple[int, str | None]] = field(default_factory=list)


@dataclass(slots=True)
class SemesterTransferEntry:
    volunteer_id: int
    role_id: int | None
    source_row: str
    contract_signed: bool = False


class SemesterTransferService(SqlAlchemyRepository):
    async def preview_transfer(
        self,
        group_id: int,
        source_semester: int | None = None,
        target_semester: int | None = None,
    ) -> SemesterTransferPreview:
        group_stmt = (
            select(groups.c.id, groups.c.name)
            .where(groups.c.id == group_id)
            .limit(1)
        )
        source_semester_stmt = select(func.max(role_assignments.c.semester)).where(
            role_assignments.c.group_id == group_id
        )
        session = self.session
        group_row = (await session.execute(group_stmt)).mappings().first()
        if group_row is None:
            raise SemesterTransferGroupNotFoundError(
                f"Group {group_id} was not found."
            )
        resolved_source = (
            source_semester
            or (await session.execute(source_semester_stmt)).scalar_one_or_none()
        )
        if resolved_source is None:
            resolved_source = get_current_semester_code()

        members_stmt = (
            select(
                role_assignments.c.id,
                role_assignments.c.volunteer_id,
                func.concat_ws(" ", volunteer_records.c.first_name, volunteer_records.c.last_name).label(
                    "volunteer_name"
                ),
                role_assignments.c.role_id,
                assignment_roles.c.name.label("verv_navn"),
                assignment_roles.c.archived,
                role_assignments.c.contract_signed,
            )
            .select_from(
                role_assignments.join(
                    volunteer_records, volunteer_records.c.id == role_assignments.c.volunteer_id
                ).outerjoin(assignment_roles, assignment_roles.c.id == role_assignments.c.role_id)
            )
            .where(role_assignments.c.group_id == group_id)
            .where(role_assignments.c.semester == resolved_source)
            .order_by(
                volunteer_records.c.last_name.asc(),
                volunteer_records.c.first_name.asc(),
                role_assignments.c.id.asc(),
            )
        )
        member_rows = (await session.execute(members_stmt)).mappings().all()

        replacements = []
        if any(row["archived"] or row["role_id"] is None for row in member_rows):
            choices = select(assignment_roles.c.id, assignment_roles.c.name).where(
                assignment_roles.c.group_id == group_id,
                assignment_roles.c.archived.is_(False),
            ).order_by(assignment_roles.c.name, assignment_roles.c.id)
            replacements = [(key, name) for key, name in await session.execute(choices)]

        resolved_target = target_semester or _default_target_semester(resolved_source)
        targets = await self._target_roles(
            group_id, resolved_target, {row["volunteer_id"] for row in member_rows}
        )
        return SemesterTransferPreview(
            group_id=group_row["id"],
            group_name=group_row["name"],
            source_semester=resolved_source,
            source_semester_label=format_semester_code(resolved_source),
            target_semester=resolved_target,
            target_semester_label=format_semester_code(resolved_target),
            replacements=replacements,
            candidates=[
                SemesterTransferCandidate(
                    volunteer_id=row["volunteer_id"],
                    volunteer_name=row["volunteer_name"]
                    or f"Volunteer {row['volunteer_id']}",
                    role_id=row["role_id"],
                    role_name=row["verv_navn"],
                    archived=bool(row["archived"]),
                    contract_signed=row["contract_signed"],
                    source_history_id=row["id"],
                    target_roles=targets.get(row["volunteer_id"], set()),
                )
                for row in member_rows
            ],
        )

    async def _target_roles(
        self, group_id: int, semester: int, volunteers: set[int], *, lock: bool = False
    ) -> dict[int, set[int | None]]:
        stmt = select(role_assignments.c.volunteer_id, role_assignments.c.role_id).where(
            role_assignments.c.group_id == group_id,
            role_assignments.c.semester == semester,
            role_assignments.c.volunteer_id.in_(volunteers),
        )
        if lock:
            stmt = stmt.order_by(role_assignments.c.id).with_for_update(read=True)
        targets: dict[int, set[int | None]] = {}
        for volunteer_id, role_id in await self.session.execute(stmt):
            targets.setdefault(volunteer_id, set()).add(role_id)
        return targets

    async def apply_transfer(
        self, group_id: int, source_semester: int, target_semester: int,
        entries: list[SemesterTransferEntry], *, actor_id: int,
    ) -> int:
        session = self.session
        group_exists = await session.scalar(
            select(groups.c.id).where(groups.c.id == group_id).with_for_update()
        )
        if group_exists is None:
            raise SemesterTransferGroupNotFoundError(f"Group {group_id} was not found.")
        if target_semester <= source_semester or any(
            code % 10 not in (1, 2) for code in (source_semester, target_semester)
        ):
            raise InvalidTransferSourceError("Expected a later target semester.")

        # Serialize retries on the group and hold the source rows through insertion.
        source = (
            select(role_assignments.c.id, role_assignments.c.volunteer_id, role_assignments.c.role_id)
            .where(
                role_assignments.c.group_id == group_id,
                role_assignments.c.semester == source_semester,
            )
            .order_by(role_assignments.c.id)
            .with_for_update(read=True)
        )
        roster = {
            (volunteer_id, f"{history_id}:{role_id}"): role_id
            for history_id, volunteer_id, role_id in await session.execute(source)
        }
        submitted = {(entry.volunteer_id, entry.source_row) for entry in entries}
        if not entries or len(entries) != len(roster) or submitted != roster.keys():
            raise InvalidTransferSourceError("Source assignments no longer match the preview.")

        volunteer_ids = {entry.volunteer_id for entry in entries}
        role_ids = {entry.role_id for entry in entries}
        choices = (
            select(assignment_roles.c.id, assignment_roles.c.archived)
            .where(
                assignment_roles.c.group_id == group_id,
                assignment_roles.c.id.in_(role_ids.union(roster.values())),
            )
            .order_by(assignment_roles.c.id)
            .with_for_update(read=True)
        )
        archived = dict((await session.execute(choices)).all())
        for entry in entries:
            original = roster[entry.volunteer_id, entry.source_row]
            if archived.get(entry.role_id, True) or (
                original is not None and not archived.get(original, False) and original != entry.role_id
            ):
                raise InvalidTransferRoleError(
                    f"Invalid transfer role {entry.role_id} for group {group_id}."
                )
        targets = await self._target_roles(group_id, target_semester, volunteer_ids, lock=True)
        for entry in entries:
            if entry.volunteer_id in targets and entry.role_id not in targets[entry.volunteer_id]:
                raise TransferTargetConflictError(
                    f"Conflicting target assignments for volunteer {entry.volunteer_id}."
                )
        # An archived role can be replaced by another role carried by the same person.
        unique_entries = {(entry.volunteer_id, entry.role_id): entry for entry in entries}
        values = [
            {
                "volunteer_id": entry.volunteer_id,
                "group_id": group_id,
                "role_id": entry.role_id,
                "semester": target_semester,
                "contract_signed": entry.contract_signed,
            }
            for entry in unique_entries.values()
            if entry.volunteer_id not in targets
        ]
        if not values:
            return 0
        await session.execute(insert(role_assignments), values)
        await session.execute(
            insert(domain_events).values(
                event_type="group_semester_transferred",
                actor_user_account_id=actor_id,
                subject_type="group",
                subject_id=group_id,
                payload={
                    "previous_state": "unassigned",
                    "source_semester": source_semester,
                    "target_semester": target_semester,
                    "inserted_count": len(values),
                },
                occurred_at=datetime.now(UTC),
            )
        )
        return len(values)


def _default_target_semester(source_semester: int) -> int:
    current = get_current_semester_code()
    return (
        current
        if current > source_semester
        else get_next_semester_code(source_semester)
    )
