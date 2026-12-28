"""Database access for the shifts module.

Reads other modules' tables (groups, volunteers, verv, qualifications, courses, group admins) and
writes only its own. Every method runs in the request-scoped session; nothing here commits.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import and_, case, delete, func, literal, or_, select, update
from sqlalchemy.dialects.postgresql import insert

from app.domain.admin_accounts.tables import group_admin_memberships, user_accounts
from app.shared.course_requirements import requirement_source
from app.domain.courses.tables import course_equivalences, course_completions, courses, group_course_requirements
from app.domain.groups.tables import groups
from app.domain.qualifications.tables import volunteer_qualifications
from app.domain.role_assignments.tables import assignment_roles, role_assignments
from app.domain.shifts.queries import PLACEMENT_FROM, ShiftsQueries
from app.domain.shifts.tables import (
    shift_absences,
    shift_absence_approvals,
    shift_closed_periods,
    shift_group_settings,
    shift_placements,
    shift_places,
    shift_template_places,
    shift_templates,
    shift_venues,
    shift_volunteer_weeks,
    shift_weeks,
    shifts,
)
from app.domain.shifts.wish_repository import WishRepository
from app.domain.volunteer_applications.tables import volunteer_application_invites
from app.domain.volunteers.tables import volunteer_records

Row = dict[str, Any]

_SHIFT_COLUMNS = (
    shifts.c.id,
    shifts.c.group_id,
    shifts.c.template_id,
    shifts.c.shift_number,
    shifts.c.title,
    shifts.c.starts_at,
    shifts.c.ends_at,
    shifts.c.cancelled,
    shift_venues.c.name.label("venue"),
    shift_venues.c.min_age,
)
_SHIFT_FROM = shifts.join(shift_venues, shift_venues.c.id == shifts.c.venue_id)

_PLACEMENT_COLUMNS = (
    shift_placements.c.id,
    shift_placements.c.place_id,
    shift_placements.c.volunteer_id,
    shift_placements.c.arrives_at,
    shift_placements.c.leaves_at,
    shift_placements.c.absent,
    shift_placements.c.absence_message,
    shift_places.c.shift_id,
    shift_places.c.place_kind,
)


class ShiftsRepository(ShiftsQueries, WishRepository):
    # Groups and access

    async def group_tree(self) -> dict[int, tuple[int | None, str]]:
        rows = await self.fetch_all_mappings(
            select(groups.c.id, groups.c.parent_group_id, groups.c.name)
        )
        return {row["id"]: (row["parent_group_id"], row["name"]) for row in rows}

    async def holds_current_role(
        self, auth_user_id: UUID, group_id: int, semester: int, role_ids: set[int]
    ) -> bool:
        stmt = (
            select(role_assignments.c.id)
            .join(assignment_roles, assignment_roles.c.id == role_assignments.c.role_id)
            .join(user_accounts, user_accounts.c.volunteer_id == role_assignments.c.volunteer_id)
            .where(
                user_accounts.c.auth_user_id == auth_user_id,
                role_assignments.c.group_id == group_id,
                assignment_roles.c.group_id == group_id,
                assignment_roles.c.archived.is_(False),
                role_assignments.c.semester == semester,
                role_assignments.c.role_id.in_(role_ids),
            )
        )
        return bool(await self.fetch_scalar(select(stmt.exists())))

    async def managed_group_ids(self, auth_user_id: UUID) -> set[int]:
        stmt = select(group_admin_memberships.c.group_id).where(
            group_admin_memberships.c.auth_user_id == auth_user_id
        )
        return set(await self.fetch_scalars_all(stmt))

    async def settings(self, group_id: int) -> Row | None:
        return await self.fetch_first_mapping(
            select(shift_group_settings).where(shift_group_settings.c.group_id == group_id)
        )

    async def enabled_settings(self) -> list[Row]:
        return await self.fetch_all_mappings(
            select(shift_group_settings).where(shift_group_settings.c.enabled.is_(True))
        )

    async def save_settings(
        self,
        group_id: int,
        enabled: bool,
        pool_group_id: int | None,
        training_shifts_needed: int,
    ) -> None:
        values = {
            "enabled": enabled,
            "pool_group_id": pool_group_id,
            "training_shifts_needed": training_shifts_needed,
        }
        await self.execute(
            insert(shift_group_settings)
            .values(group_id=group_id, **values)
            .on_conflict_do_update(
                index_elements=[shift_group_settings.c.group_id],
                set_={**values, "updated_at": func.now()},
            )
        )

    # Volunteers

    async def volunteer(self, volunteer_id: int) -> Row | None:
        return await self.fetch_first_mapping(
            select(
                volunteer_records.c.id,
                volunteer_records.c.first_name,
                volunteer_records.c.last_name,
                volunteer_records.c.birth_date,
            ).where(volunteer_records.c.id == volunteer_id)
        )

    async def volunteers(self, volunteer_ids: set[int]) -> list[Row]:
        if not volunteer_ids:
            return []
        return await self.fetch_all_mappings(
            select(
                volunteer_records.c.id,
                volunteer_records.c.first_name,
                volunteer_records.c.last_name,
                volunteer_records.c.birth_date,
            ).where(volunteer_records.c.id.in_(volunteer_ids))
        )

    async def memberships(self, volunteer_ids: set[int], semesters: set[int]) -> list[Row]:
        if not volunteer_ids or not semesters:
            return []
        return await self.fetch_all_mappings(
            select(
                role_assignments.c.volunteer_id,
                role_assignments.c.semester,
                role_assignments.c.group_id,
            )
            .where(
                role_assignments.c.volunteer_id.in_(volunteer_ids),
                role_assignments.c.semester.in_(semesters),
            )
            .distinct()
        )

    async def volunteer_of_account(self, auth_user_id: UUID) -> int | None:
        """The volunteer profile linked to a leader's account, if any."""
        stmt = select(user_accounts.c.volunteer_id).where(
            user_accounts.c.auth_user_id == auth_user_id
        )
        return await self.fetch_scalar(stmt)

    async def member_group_ids(self, volunteer_id: int, semesters: set[int]) -> set[int]:
        stmt = select(role_assignments.c.group_id).where(
            role_assignments.c.volunteer_id == volunteer_id,
            role_assignments.c.semester.in_(semesters),
        )
        return set(await self.fetch_scalars_all(stmt))

    async def members(self, group_ids: set[int], semesters: set[int]) -> list[Row]:
        """Volunteers with a verv in one of ``semesters`` in one of ``group_ids``, one row per
        group."""
        if not group_ids:
            return []
        stmt = (
            select(
                volunteer_records.c.id,
                volunteer_records.c.first_name,
                volunteer_records.c.last_name,
                role_assignments.c.group_id,
            )
            .join(role_assignments, role_assignments.c.volunteer_id == volunteer_records.c.id)
            .where(
                role_assignments.c.group_id.in_(group_ids),
                role_assignments.c.semester.in_(semesters),
            )
            .distinct()
        )
        return await self.fetch_all_mappings(stmt)

    async def qualifications(self, volunteer_ids: set[int], group_ids: set[int]) -> list[Row]:
        if not volunteer_ids or not group_ids:
            return []
        q = volunteer_qualifications
        return await self.fetch_all_mappings(
            select(
                q.c.volunteer_id,
                q.c.group_id,
                q.c.place_kind,
                q.c.status,
                q.c.takes_trainees,
                q.c.created_at,
            ).where(
                q.c.volunteer_id.in_(volunteer_ids), q.c.group_id.in_(group_ids)
            )
        )

    async def trials(self, volunteer_ids: set[int]) -> list[Row]:
        """Applications on trial for these volunteers, with the group of the trial verv. Read
        only: the applications module owns them, and a trial that is decided is gone from here."""
        if not volunteer_ids:
            return []
        invites = volunteer_application_invites
        stmt = (
            select(
                invites.c.promoted_volunteer_id.label("volunteer_id"),
                role_assignments.c.group_id,
                invites.c.trial_started_at,
                invites.c.trial_ends_at,
            )
            .select_from(
                invites.join(role_assignments, role_assignments.c.id == invites.c.trial_assignment_id)
            )
            .where(
                invites.c.status == "trial",
                invites.c.promoted_volunteer_id.in_(volunteer_ids),
                invites.c.trial_ends_at.is_not(None),
            )
        )
        return await self.fetch_all_mappings(stmt)

    async def required_courses(self, group_ids: list[int]) -> list[Row]:
        req = group_course_requirements
        rows = await self.fetch_all_mappings(
            select(courses.c.id, courses.c.name, req.c.group_id, req.c.required)
            .join(req, req.c.course_id == courses.c.id)
            .where(req.c.group_id.in_(group_ids), courses.c.is_active)
            .order_by(courses.c.name, courses.c.id)
        )
        settings: dict[int, dict[int, bool]] = {}
        for row in rows:
            settings.setdefault(row["id"], {})[row["group_id"]] = row["required"]
        return [row for row in rows if row["required"] and
                row["group_id"] == requirement_source(group_ids, settings[row["id"]])]

    async def completions(self, volunteer_ids: set[int], course_ids: set[int]) -> list[Row]:
        if not volunteer_ids or not course_ids:
            return []
        c = course_completions
        # Project direct alternatives onto the required ID for this check only.
        # Every option still uses the actual completion semester.
        pair = course_equivalences.c
        stmt = select(c.c.volunteer_id, c.c.course_id, c.c.completed_semester).where(
            c.c.volunteer_id.in_(volunteer_ids), c.c.course_id.in_(course_ids)
        )
        alternatives = [
            select(c.c.volunteer_id, required.label("course_id"), c.c.completed_semester)
            .join_from(c, course_equivalences, c.c.course_id == alternative)
            .where(c.c.volunteer_id.in_(volunteer_ids), required.in_(course_ids))
            for required, alternative in (
                (pair.first_id, pair.second_id), (pair.second_id, pair.first_id)
            )
        ]
        return await self.fetch_all_mappings(stmt.union_all(*alternatives))

    async def lock_volunteers(self, volunteer_ids: set[int]) -> None:
        """One change at a time to where these people are placed, until the transaction ends. The
        overlap rule looks at every shift they have, and locking one shift doesn't cover that."""
        for volunteer_id in sorted(volunteer_ids):
            await self.execute(
                select(
                    func.pg_advisory_xact_lock(
                        func.hashtextextended(f"shift-volunteer:{volunteer_id}", 0)
                    )
                )
            )

    # Shifts, places and placements

    async def shift(self, shift_id: int, *, lock: bool = False) -> Row | None:
        stmt = select(*_SHIFT_COLUMNS).select_from(_SHIFT_FROM).where(shifts.c.id == shift_id)
        if lock:
            # FOR NO KEY UPDATE: changes to the shift wait for each other, but saving a wish for it
            # doesn't, since a wish only needs the shift to exist.
            stmt = stmt.with_for_update(of=shifts, key_share=True)
        return await self.fetch_first_mapping(stmt)

    async def shifts_between(
        self, group_ids: set[int], starts: datetime, ends: datetime | None
    ) -> list[Row]:
        """Shifts starting from ``starts`` and before ``ends`` (no end when ``None``)."""
        if not group_ids:
            return []
        stmt = (
            select(*_SHIFT_COLUMNS)
            .select_from(_SHIFT_FROM)
            .where(
                shifts.c.group_id.in_(group_ids),
                shifts.c.starts_at >= starts,
                *([shifts.c.starts_at < ends] if ends is not None else []),
            )
            .order_by(shifts.c.starts_at, shifts.c.id)
        )
        return await self.fetch_all_mappings(stmt)

    async def place(self, place_id: int) -> Row | None:
        return await self.fetch_first_mapping(
            select(shift_places).where(shift_places.c.id == place_id)
        )

    async def places(self, shift_ids: list[int]) -> list[Row]:
        if not shift_ids:
            return []
        return await self.fetch_all_mappings(
            select(shift_places)
            .where(shift_places.c.shift_id.in_(shift_ids))
            .order_by(shift_places.c.shift_id, shift_places.c.position, shift_places.c.id)
        )

    async def placement(self, placement_id: int) -> Row | None:
        return await self.fetch_first_mapping(
            select(*_PLACEMENT_COLUMNS)
            .select_from(PLACEMENT_FROM)
            .where(shift_placements.c.id == placement_id)
        )

    async def placements_on_shifts(self, shift_ids: list[int]) -> list[Row]:
        if not shift_ids:
            return []
        stmt = (
            select(
                *_PLACEMENT_COLUMNS,
                volunteer_records.c.first_name,
                volunteer_records.c.last_name,
            )
            .select_from(
                PLACEMENT_FROM.join(
                    volunteer_records, volunteer_records.c.id == shift_placements.c.volunteer_id
                )
            )
            .where(shift_places.c.shift_id.in_(shift_ids))
            .order_by(shift_placements.c.id)
        )
        return await self.fetch_all_mappings(stmt)

    async def volunteer_placements(
        self, volunteer_ids: set[int], starts: datetime, ends: datetime
    ) -> list[Row]:
        """Placements, absent ones included, on shifts starting from ``starts`` to ``ends``."""
        if not volunteer_ids:
            return []
        stmt = (
            select(
                *_PLACEMENT_COLUMNS,
                shifts.c.group_id,
                shifts.c.title,
                shifts.c.starts_at,
                shifts.c.ends_at,
                shift_venues.c.name.label("venue"),
            )
            .select_from(
                PLACEMENT_FROM.join(shifts, shifts.c.id == shift_places.c.shift_id).join(
                    shift_venues, shift_venues.c.id == shifts.c.venue_id
                )
            )
            .where(
                shift_placements.c.volunteer_id.in_(volunteer_ids),
                shifts.c.cancelled.is_(False),
                shifts.c.starts_at >= starts,
                shifts.c.starts_at < ends,
            )
            .order_by(shifts.c.starts_at)
        )
        return await self.fetch_all_mappings(stmt)

    async def insert_placement(
        self,
        place_id: int,
        volunteer_id: int,
        placed_by: UUID | None,
        *,
        arrives_at: datetime | None = None,
        leaves_at: datetime | None = None,
    ) -> int:
        placement_id = await self.fetch_scalar(
            insert(shift_placements)
            .values(
                place_id=place_id,
                volunteer_id=volunteer_id,
                placed_by=placed_by,
                arrives_at=arrives_at,
                leaves_at=leaves_at,
            )
            .returning(shift_placements.c.id)
        )

        await self._bind_approval(placement_id, place_id, volunteer_id)
        return placement_id

    async def _bind_approval(self, placement_id: int, place_id: int, volunteer_id: int) -> None:
        # Once used, the exception follows this Placement only and disappears on removal.
        a = shift_absence_approvals
        await self.execute(update(a).where(
            a.c.place_id == place_id,
            a.c.placement_id.is_(None),
            a.c.absence_id.in_(select(shift_absences.c.placement_id).where(
                shift_absences.c.volunteer_id == volunteer_id
            )),
        ).values(placement_id=placement_id))

        await self._close_vacancy(place_id)

    async def _close_vacancy(self, place_id: int) -> None:
        # A new holder or a returning absent holder ends outstanding offers.
        a = shift_absence_approvals
        await self.execute(delete(a).where(a.c.place_id == place_id, a.c.placement_id.is_(None)))

    async def update_placement(self, placement_id: int, **values: Any) -> None:
        if "place_id" in values:
            a = shift_absence_approvals
            await self.execute(delete(a).where(a.c.placement_id == placement_id))
            volunteer_id = await self.fetch_scalar(select(shift_placements.c.volunteer_id).where(
                shift_placements.c.id == placement_id
            ))
            await self._bind_approval(placement_id, values["place_id"], volunteer_id)
        await self.execute(
            update(shift_placements).where(shift_placements.c.id == placement_id).values(**values)
        )

    async def delete_placements(self, placement_ids: list[int]) -> None:
        if placement_ids:
            await self.execute(
                delete(shift_placements).where(shift_placements.c.id.in_(placement_ids))
            )

    async def add_place(self, shift_id: int, place_kind: str) -> int:
        position = await self.fetch_scalar(
            select(func.coalesce(func.max(shift_places.c.position) + 1, 0)).where(
                shift_places.c.shift_id == shift_id
            )
        )
        return await self.fetch_scalar(
            insert(shift_places)
            .values(shift_id=shift_id, place_kind=place_kind, position=position)
            .returning(shift_places.c.id)
        )

    async def delete_place(self, place_id: int) -> None:
        await self.execute(delete(shift_places).where(shift_places.c.id == place_id))

    async def cancel_shift(self, shift_id: int) -> None:
        await self.execute(update(shifts).where(shifts.c.id == shift_id).values(cancelled=True))

    async def insert_shift(
        self,
        *,
        group_id: int,
        template_id: int,
        shift_number: int,
        venue_id: int,
        title: str,
        starts_at: datetime,
        ends_at: datetime,
        place_kinds: list[str],
    ) -> int | None:
        """Creates the shift and its places. None when the template already has a shift then."""
        shift_id = await self.fetch_scalar(
            insert(shifts)
            .values(
                group_id=group_id,
                template_id=template_id,
                shift_number=shift_number,
                venue_id=venue_id,
                title=title,
                starts_at=starts_at,
                ends_at=ends_at,
            )
            .on_conflict_do_nothing(constraint="shifts_template_start_key")
            .returning(shifts.c.id)
        )
        if shift_id is not None:
            await self.execute(
                insert(shift_places),
                [
                    {"shift_id": shift_id, "place_kind": kind, "position": position}
                    for position, kind in enumerate(place_kinds)
                ],
            )
        return shift_id

    # Weeks

    async def week_state(self, group_id: int, week_start: date) -> str | None:
        return await self.fetch_scalar(
            select(shift_weeks.c.state).where(
                shift_weeks.c.group_id == group_id, shift_weeks.c.week_start == week_start
            )
        )

    async def weeks_of(
        self, group_week_pairs: set[tuple[int, date]]
    ) -> dict[tuple[int, date], Row]:
        """The rows of these (group, week) pairs. A week without a row is a draft."""
        if not group_week_pairs:
            return {}
        conditions = [
            and_(shift_weeks.c.group_id == group_id, shift_weeks.c.week_start == week)
            for group_id, week in group_week_pairs
        ]
        rows = await self.fetch_all_mappings(select(shift_weeks).where(or_(*conditions)))
        return {(row["group_id"], row["week_start"]): row for row in rows}

    async def week_states(
        self, group_week_pairs: set[tuple[int, date]]
    ) -> dict[tuple[int, date], str]:
        return {pair: row["state"] for pair, row in (await self.weeks_of(group_week_pairs)).items()}

    async def week_row(self, group_id: int, week_start: date) -> Row | None:
        return await self.fetch_first_mapping(
            select(shift_weeks).where(
                shift_weeks.c.group_id == group_id, shift_weeks.c.week_start == week_start
            )
        )

    async def week_rows(self, group_id: int, first: date, last: date) -> list[Row]:
        return await self.fetch_all_mappings(
            select(shift_weeks).where(
                shift_weeks.c.group_id == group_id,
                shift_weeks.c.week_start >= first,
                shift_weeks.c.week_start <= last,
            )
        )

    async def lock_week(self, group_id: int, week_start: date) -> Row:
        """The week's row, created as a draft when missing, locked until the transaction ends."""
        await self.execute(
            insert(shift_weeks)
            .values(group_id=group_id, week_start=week_start, state="draft")
            .on_conflict_do_nothing(index_elements=[shift_weeks.c.group_id, shift_weeks.c.week_start])
        )
        return await self.fetch_one_mapping(
            select(shift_weeks)
            .where(shift_weeks.c.group_id == group_id, shift_weeks.c.week_start == week_start)
            .with_for_update()
        )

    async def bump_week(self, group_id: int, week_start: date, leader: UUID | None) -> None:
        """One more version; a leader's change to a published week is marked."""
        w = shift_weeks
        changed = and_(w.c.state == "published", literal(leader is not None))
        await self.execute(
            update(w)
            .where(w.c.group_id == group_id, w.c.week_start == week_start)
            .values(
                version=w.c.version + 1,
                updated_at=func.now(),
                changed_after_publish_at=case((changed, func.now()), else_=w.c.changed_after_publish_at),
                changed_after_publish_by=case((changed, leader), else_=w.c.changed_after_publish_by),
            )
        )

    async def set_week_state(self, group_id: int, week_start: date, state: str) -> None:
        """Publishing, or setting back to draft, clears the "changed after publish" mark. The
        first publish sets ``published_at``, publishing again keeps it, and a draft clears it."""
        w = shift_weeks
        published = state == "published"
        await self.execute(
            update(w)
            .where(w.c.group_id == group_id, w.c.week_start == week_start)
            .values(
                state=state,
                changed_after_publish_at=None,
                changed_after_publish_by=None,
                # The real time, not the transaction's, so it orders against wishes set in the same one.
                published_at=func.coalesce(w.c.published_at, func.clock_timestamp())
                if published
                else None,
                updated_at=func.now(),
            )
        )

    # Volunteer weeks

    async def volunteer_weeks(self, volunteer_ids: set[int], weeks: set[date]) -> list[Row]:
        if not volunteer_ids or not weeks:
            return []
        return await self.fetch_all_mappings(
            select(shift_volunteer_weeks).where(
                shift_volunteer_weeks.c.volunteer_id.in_(volunteer_ids),
                shift_volunteer_weeks.c.week_start.in_(weeks),
            )
        )

    async def set_volunteer_week(
        self, volunteer_id: int, week_start: date, updated_by: UUID | None, **values: Any
    ) -> None:
        t = shift_volunteer_weeks
        await self.execute(
            insert(t)
            .values(volunteer_id=volunteer_id, week_start=week_start, updated_by=updated_by, **values)
            .on_conflict_do_update(
                index_elements=[t.c.volunteer_id, t.c.week_start],
                set_={**values, "updated_by": updated_by, "updated_at": func.now()},
            )
        )

    async def clear_absence_messages(self, starts_before: datetime) -> int:
        """Clears the text on shifts that start before this. Returns how many had one."""
        old = select(shift_places.c.id).join(shifts).where(shifts.c.starts_at < starts_before)
        result = await self.session.execute(
            update(shift_placements)
            .where(shift_placements.c.absence_message.is_not(None), shift_placements.c.place_id.in_(old))
            .values(absence_message=None)
        )
        return result.rowcount

    async def clear_week_notes(self, weeks_before: date) -> int:
        """Clears the notes for weeks that start before this. Returns how many there were."""
        result = await self.session.execute(
            update(shift_volunteer_weeks)
            .where(
                shift_volunteer_weeks.c.note.is_not(None),
                shift_volunteer_weeks.c.week_start < weeks_before,
            )
            .values(note=None)
        )
        return result.rowcount

    # Templates, venues and closed periods

    async def venue_exists(self, venue_id: int) -> bool:
        stmt = select(shift_venues.c.id).where(shift_venues.c.id == venue_id)
        return await self.fetch_scalar(stmt) is not None

    async def lock_schedule(self, group_id: int) -> None:
        await self.fetch_scalar(select(groups.c.id).where(groups.c.id == group_id).with_for_update())

    async def set_number(self, template_id: int, number: int | None) -> None:
        await self.execute(
            update(shift_templates).where(shift_templates.c.id == template_id)
            .values(number_override=number)
        )

    async def templates(self, group_id: int, *, active_only: bool = False) -> list[Row]:
        stmt = select(shift_templates).where(shift_templates.c.group_id == group_id)
        if active_only:
            stmt = stmt.where(shift_templates.c.active.is_(True))
        return await self.fetch_all_mappings(
            stmt.order_by(shift_templates.c.weekday, shift_templates.c.start_time)
        )

    async def template_places(self, template_ids: list[int]) -> list[Row]:
        if not template_ids:
            return []
        return await self.fetch_all_mappings(
            select(shift_template_places)
            .where(shift_template_places.c.template_id.in_(template_ids))
            .order_by(shift_template_places.c.template_id, shift_template_places.c.position)
        )

    async def template_group(self, template_id: int) -> int | None:
        return await self.fetch_scalar(
            select(shift_templates.c.group_id).where(shift_templates.c.id == template_id)
        )

    async def save_template(
        self, template_id: int | None, values: dict[str, Any], place_kinds: list[str]
    ) -> int:
        if template_id is None:
            template_id = await self.fetch_scalar(
                insert(shift_templates).values(**values).returning(shift_templates.c.id)
            )
        else:
            await self.execute(
                update(shift_templates).where(shift_templates.c.id == template_id).values(**values)
            )
            await self.execute(
                delete(shift_template_places).where(
                    shift_template_places.c.template_id == template_id
                )
            )
        await self.execute(
            insert(shift_template_places),
            [
                {"template_id": template_id, "place_kind": kind, "position": position}
                for position, kind in enumerate(place_kinds)
            ],
        )
        return template_id

    async def closed_periods(self, group_id: int) -> list[Row]:
        return await self.fetch_all_mappings(
            select(shift_closed_periods)
            .where(shift_closed_periods.c.group_id == group_id)
            .order_by(shift_closed_periods.c.starts_on)
        )

    async def add_closed_period(
        self, group_id: int, starts_on: date, ends_on: date, label: str
    ) -> int:
        return await self.fetch_scalar(
            insert(shift_closed_periods)
            .values(group_id=group_id, starts_on=starts_on, ends_on=ends_on, label=label)
            .returning(shift_closed_periods.c.id)
        )

    async def remove_closed_period(self, period_id: int, group_id: int) -> bool:
        removed = await self.fetch_scalar(
            delete(shift_closed_periods)
            .where(
                shift_closed_periods.c.id == period_id,
                shift_closed_periods.c.group_id == group_id,
            )
            .returning(shift_closed_periods.c.id)
        )
        return removed is not None

    async def record_absence(self, placement: Row, shift: Row, absent: bool) -> None:
        if absent:
            await self.session.execute(insert(shift_absences).values(
                placement_id=placement["id"], volunteer_id=placement["volunteer_id"],
                group_id=shift["group_id"], shift_id=shift["id"],
                starts_at=placement["arrives_at"] or shift["starts_at"],
                ends_at=placement["leaves_at"] or shift["ends_at"],
            ).on_conflict_do_nothing())
        else:
            if placement["absent"]:
                await self._close_vacancy(placement["place_id"])
            await self.session.execute(delete(shift_absences).where(
                shift_absences.c.placement_id == placement["id"]
            ))

    async def revise_absence(self, placement_id: int, shift: Row, starts: datetime, ends: datetime) -> None:
        """Keep the last reported interval after cover. An exception for the old span cannot follow."""
        a = shift_absences.c
        changed = await self.fetch_scalar(
            update(shift_absences).where(
                a.placement_id == placement_id,
                or_(a.shift_id != shift["id"], a.starts_at != starts, a.ends_at != ends),
            ).values(
                group_id=shift["group_id"], shift_id=shift["id"], starts_at=starts, ends_at=ends,
            ).returning(a.placement_id)
        )
        if changed is not None:
            await self.execute(delete(shift_absence_approvals).where(
                shift_absence_approvals.c.absence_id == placement_id
            ))

    async def absences(self, ids: set[int], starts: datetime, ends: datetime) -> list[Row]:
        a, approvals = shift_absences, shift_absence_approvals
        return await self.fetch_all_mappings(
            select(a, approvals.c.place_id).select_from(
                a.join(shifts, shifts.c.id == a.c.shift_id)
                .outerjoin(approvals, approvals.c.absence_id == a.c.placement_id)
            ).where(a.c.volunteer_id.in_(ids), a.c.starts_at < ends,
                    a.c.ends_at > starts, shifts.c.cancelled.is_(False))
        )

    async def approve_absence(self, absence_id: int, place_id: int, actor_id: UUID) -> None:
        await self.session.execute(insert(shift_absence_approvals).values(
            absence_id=absence_id, place_id=place_id, approved_by=actor_id,
        ).on_conflict_do_nothing())
