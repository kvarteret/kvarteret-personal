"""The volunteer's side: own shifts, free places to take or ask for, wishes, absence, the week note
and the bars a board member works in.
"""

from __future__ import annotations

from datetime import date, timedelta

from app.domain.qualifications.tables import PlaceKind
from app.domain.shifts.errors import (
    InvalidInputError,
    NotFoundError,
    NotPermittedError,
    ShiftEndedError,
    ShiftStartedError,
    WeekPublishedError,
)
from app.domain.shifts.facts import (
    Facts,
    oslo_day,
    semester_of,
)
from app.domain.shifts.models import (
    Actor,
    FreePlace,
    OwnPlacement,
    Placement,
    WishItem,
)
from app.domain.shifts.repository import Row
from app.domain.shifts.rules import (
    week_bounds,
    week_start,
)
from app.domain.shifts.tables import WeekState, WishAnswer
from app.domain.shifts.service_base import ShiftsServiceBase


class VolunteerMixin(ShiftsServiceBase):
    async def list_free_places(
        self, volunteer_id: int, first: date, last: date, actor: Actor
    ) -> list[FreePlace]:
        self._require_self(actor, volunteer_id)
        groups = await self._own_groups(volunteer_id, oslo_day(self._clock()))
        starts, _ = week_bounds(first)
        _, ends = week_bounds(last)
        now = self._clock()
        shift_rows = [
            s
            for s in await self.repository.shifts_between(groups, starts, ends)
            if not s["cancelled"] and s["starts_at"] > now and first <= oslo_day(s["starts_at"]) <= last
        ]
        facts = await Facts.load(self.repository, shift_rows, set())
        free = []
        for shift in shift_rows:
            if facts.week_state(shift) is not WeekState.PUBLISHED:
                continue
            for place_id, place in facts.places.items():
                held = any(
                    p["place_id"] == place_id and not p["absent"] for p in facts.placements
                )
                if place["shift_id"] == shift["id"] and not held:
                    free.append(
                        FreePlace(
                            place_id,
                            PlaceKind(place["place_kind"]),
                            shift["id"],
                            shift["group_id"],
                            shift["title"],
                            shift["venue"],
                            shift["starts_at"],
                            shift["ends_at"],
                        )
                    )
        return free

    async def list_placements(self, volunteer_id: int, actor: Actor) -> list[OwnPlacement]:
        self._require_self(actor, volunteer_id)
        now = self._clock()
        rows = await self.repository.volunteer_placements(
            {volunteer_id}, now - timedelta(days=1), now + timedelta(days=366)
        )
        # Only published weeks: a draft is the leaders' plan and may still change, so the
        # volunteer sees a shift once its week is published.
        def week_of(r: Row) -> tuple[int, date]:
            return r["group_id"], week_start(oslo_day(r["starts_at"]))

        states = await self.repository.week_states({week_of(r) for r in rows})
        return [
            OwnPlacement(
                placement_id=r["id"],
                place_kind=PlaceKind(r["place_kind"]),
                shift_id=r["shift_id"],
                group_id=r["group_id"],
                title=r["title"],
                venue=r["venue"],
                starts_at=r["starts_at"],
                ends_at=r["ends_at"],
                arrives_at=r["arrives_at"],
                leaves_at=r["leaves_at"],
                absent=r["absent"],
            )
            for r in rows
            if (r["leaves_at"] or r["ends_at"]) > now
            and states.get(week_of(r)) == WeekState.PUBLISHED
        ]

    async def list_wishes(self, volunteer_id: int, month: date, actor: Actor) -> list[WishItem]:
        self._require_self(actor, volunteer_id)
        first = month.replace(day=1)
        last = (first + timedelta(days=32)).replace(day=1) - timedelta(days=1)
        groups = await self._own_groups(volunteer_id, first)
        starts, _ = week_bounds(first)
        _, ends = week_bounds(last)
        shift_rows = [
            s
            for s in await self.repository.shifts_between(groups, starts, ends)
            if not s["cancelled"] and first <= oslo_day(s["starts_at"]) <= last
        ]
        facts = await Facts.load(self.repository, shift_rows, {volunteer_id})
        return [
            WishItem(
                s["id"], s["group_id"], s["title"], s["starts_at"], s["ends_at"],
                facts.wish(volunteer_id, s),
            )
            for s in shift_rows
            if facts.week_state(s) is WeekState.DRAFT
        ]

    async def report_absence(
        self, placement_id: int, actor: Actor, message: str | None = None
    ) -> Placement:
        return await self._set_absence(placement_id, actor, absent=True, message=message)

    async def withdraw_absence(self, placement_id: int, actor: Actor) -> Placement:
        return await self._set_absence(placement_id, actor, absent=False, message=None)

    async def _set_absence(
        self, placement_id: int, actor: Actor, *, absent: bool, message: str | None
    ) -> Placement:
        placement, shift = await self._placement_and_shift(placement_id, lock=True)
        if not await self._leads(actor, shift["group_id"]):
            self._require_self(actor, placement["volunteer_id"])
        if self._clock() >= shift["ends_at"]:
            raise ShiftEndedError()
        await self._touch_week(shift, actor, by_leader=False)
        await self.repository.update_placement(
            placement_id, absent=absent, absence_message=message.strip() if message else None
        )
        return (await self._result(placement_id, [])).placement

    # Wishes and weeks

    async def set_wishes(
        self, volunteer_id: int, answers: list[tuple[int, WishAnswer]], actor: Actor
    ) -> None:
        self._require_self(actor, volunteer_id)
        now = self._clock()
        for shift_id, answer in answers:
            shift = await self.repository.shift(shift_id)
            if shift is None or shift["group_id"] not in await self._own_groups(
                volunteer_id, oslo_day(shift["starts_at"])
            ):
                raise NotFoundError("Shift", shift_id)
            state = await self.repository.week_state(
                shift["group_id"], week_start(oslo_day(shift["starts_at"]))
            )
            if state == WeekState.PUBLISHED:
                raise WeekPublishedError()
            if now >= shift["starts_at"]:
                raise ShiftStartedError()
            await self.repository.set_wish(volunteer_id, shift_id, WishAnswer(answer).value)

    async def set_weekday_wish(
        self, volunteer_id: int, weekday: int, answer: WishAnswer, actor: Actor
    ) -> None:
        self._require_self(actor, volunteer_id)
        if not 0 <= weekday <= 6:
            raise InvalidInputError("weekday", "must be 0 (Monday) to 6 (Sunday)")
        semester = semester_of(oslo_day(self._clock()))
        await self.repository.set_weekday_wish(
            volunteer_id, semester, weekday, WishAnswer(answer).value
        )

    async def set_week_note(
        self, volunteer_id: int, week: date, note: str | None, actor: Actor
    ) -> None:
        monday = week_start(week)
        if actor.volunteer_id != volunteer_id and not await self._leads_volunteer(
            actor, volunteer_id, monday
        ):
            raise NotPermittedError("Not the volunteer or one of their leaders.")
        note = (note or "").strip() or None
        if note and len(note) > 280:
            raise InvalidInputError("note", "at most 280 characters")
        await self.repository.set_volunteer_week(
            volunteer_id, monday, actor.auth_user_id, note=note
        )
