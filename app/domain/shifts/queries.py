"""Shift helper lookup and published roster reads."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import and_, func, select

from app.db.repository import SqlAlchemyRepository
from app.domain.groups.tables import groups
from app.domain.qualifications.tables import volunteer_qualifications
from app.domain.role_assignments.tables import role_assignments
from app.domain.shifts.tables import (
    WeekState,
    shift_placements,
    shift_places,
    shift_venues,
    shift_weeks,
    shifts,
)
from app.domain.volunteer_applications.tables import volunteer_application_invites
from app.domain.volunteers.tables import volunteer_records

Row = dict[str, Any]

PLACEMENT_FROM = shift_placements.join(
    shift_places, shift_places.c.id == shift_placements.c.place_id
)


class ShiftsQueries(SqlAlchemyRepository):
    async def named_helpers(self, name: str) -> list[Row]:
        """Exact match only. A second match makes the identity ambiguous."""
        person = volunteer_records.c
        return await self.fetch_all_mappings(
            select(person.id, person.first_name, person.last_name)
            .where(func.lower(person.first_name + " " + person.last_name) == func.lower(name))
            .limit(2)
        )

    async def published_team(
        self, volunteer_id: int, placement_ids: list[int], now: datetime
    ) -> list[Row]:
        """Read the live grant and its roster in the same PostgreSQL snapshot.

        Include the holder so a solo Shift is distinct from a revoked Placement.
        """
        if not placement_ids:
            return []
        own = shift_placements.alias("own")
        place = shift_places.alias("own_place")
        monday = func.date_trunc("week", func.timezone("Europe/Oslo", shifts.c.starts_at))
        # Read every member's eligibility here too. An earlier batch of
        # volunteer IDs can miss a replacement on a still-published Shift.
        # UNION stops at a repeated ancestor just like facts.ancestors.
        chain = select(
            groups.c.id.label("origin"), groups.c.id, groups.c.parent_group_id
        ).cte("group_chain", recursive=True)
        chain = chain.union(
            select(chain.c.origin, groups.c.id, groups.c.parent_group_id)
            .join_from(chain, groups, groups.c.id == chain.c.parent_group_id)
        )
        q = volunteer_qualifications
        qualifications = (
            select(func.json_agg(func.json_build_object(
                "place_kind", q.c.place_kind,
                "status", q.c.status,
                "takes_trainees", q.c.takes_trainees,
            )))
            .join_from(q, chain, chain.c.id == q.c.group_id)
            .where(
                chain.c.origin == shifts.c.group_id,
                q.c.volunteer_id == shift_placements.c.volunteer_id,
            )
            .correlate(shifts, shift_placements)
            .scalar_subquery()
        )
        invites = volunteer_application_invites
        on_trial = (
            select(invites.c.promoted_volunteer_id)
            .join_from(invites, role_assignments, role_assignments.c.id == invites.c.trial_assignment_id)
            .join(chain, chain.c.id == role_assignments.c.group_id)
            .where(
                chain.c.origin == shifts.c.group_id,
                invites.c.promoted_volunteer_id == shift_placements.c.volunteer_id,
                invites.c.status == "trial",
                shifts.c.starts_at < invites.c.trial_ends_at,
            )
            .correlate(shifts, shift_placements)
            .exists()
        )
        return await self.fetch_all_mappings(
            select(
                own.c.id.label("own_id"),
                qualifications.label("qualifications"),
                on_trial.label("on_trial"),
                shift_placements.c.id,
                shift_placements.c.arrives_at,
                shift_places.c.place_kind,
                shifts.c.group_id,
                shifts.c.title,
                shifts.c.starts_at,
                shifts.c.ends_at,
                shift_venues.c.name.label("venue"),
                shift_placements.c.leaves_at,
                shifts.c.id.label("shift_id"),
                shift_placements.c.volunteer_id,
                shift_placements.c.absent,
                volunteer_records.c.first_name,
                volunteer_records.c.last_name,
            )
            .select_from(
                own.join(place, place.c.id == own.c.place_id)
                .join(shifts, shifts.c.id == place.c.shift_id)
                .join(shift_venues, shift_venues.c.id == shifts.c.venue_id)
                .join(shift_weeks, and_(
                    shift_weeks.c.group_id == shifts.c.group_id,
                    shift_weeks.c.week_start == monday,
                ))
                .join(PLACEMENT_FROM, shift_places.c.shift_id == shifts.c.id)
                .join(volunteer_records, volunteer_records.c.id == shift_placements.c.volunteer_id)
            )
            .where(
                own.c.id.in_(placement_ids),
                own.c.volunteer_id == volunteer_id,
                shifts.c.cancelled.is_(False),
                shift_weeks.c.state == WeekState.PUBLISHED,
                func.coalesce(own.c.leaves_at, shifts.c.ends_at) > now,
                func.coalesce(shift_placements.c.leaves_at, shifts.c.ends_at) > now,
            )
            .order_by(shift_placements.c.id)
        )
