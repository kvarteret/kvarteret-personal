"""Conditional draft changes. The same operation restores a previous snapshot."""

from dataclasses import dataclass
from hashlib import sha256

from app.domain.shifts.errors import (
    InvalidInputError,
    NotFoundError,
    ShiftCancelledError,
    ShiftStartedError,
    WishChangedError,
    WeekPublishedError,
)
from app.domain.shifts.facts import oslo_day, semester_of
from app.domain.shifts.models import Actor
from app.domain.shifts.repository import Row
from app.domain.shifts.service_base import ShiftsServiceBase, _week_of
from app.domain.shifts.tables import WeekState, WishAnswer


@dataclass(frozen=True)
class DraftWish:
    shift_id: int
    answer: WishAnswer | None
    inherit: bool
    revision: str


class DraftWishesMixin(ShiftsServiceBase):
    async def draft_wishes(
        self,
        volunteer_id: int,
        ids: list[int],
        actor: Actor,
        *,
        changes: list[DraftWish] | None = None,
    ) -> list[DraftWish]:
        self._require_self(actor, volunteer_id)
        if not ids or len(ids) != len(set(ids)):
            raise InvalidInputError("shift_ids", "Expected distinct shifts")
        if changes is not None and ids != [item.shift_id for item in changes]:
            raise InvalidInputError("answers", "Expected matching shifts")

        repo = self.repository
        shifts = await repo.lock_wish_shifts(ids)
        # Resolve the whole selection before exposing any Shift-specific refusal.
        unavailable = set(ids)
        groups = {}
        for shift in shifts:
            day = oslo_day(shift["starts_at"])
            if day not in groups:
                groups[day] = await self._own_groups(volunteer_id, day)
            if shift["group_id"] in groups[day]:
                unavailable.remove(shift["id"])
        if unavailable:
            raise NotFoundError("Shift", min(unavailable))
        if any(shift["cancelled"] for shift in shifts):
            raise ShiftCancelledError()

        # Publication takes the same week lock. A draft want must never become an Ask.
        versions = {}
        for key in sorted({_week_of(s) for s in shifts}):
            week = await repo.lock_week(*key)
            if week["state"] != WeekState.DRAFT:
                raise WeekPublishedError()
            versions[key] = week["version"]
        await repo.lock_wishes(volunteer_id)
        if any(s["starts_at"] <= self._clock() for s in shifts):
            raise ShiftStartedError()

        semesters = {semester_of(oslo_day(s["starts_at"])) for s in shifts}
        defaults = {
            (r["semester"], r["weekday"]): r
            for r in await repo.weekday_wishes({volunteer_id}, semesters)
        }

        async def snapshot() -> dict[int, DraftWish]:
            rows = {r["shift_id"]: r for r in await repo.wishes({volunteer_id}, ids)}
            return {
                s["id"]: _draft(s, versions[_week_of(s)], rows.get(s["id"]), defaults)
                for s in shifts
            }

        current = await snapshot()
        if changes is not None:
            for item in changes:
                if item.revision != current[item.shift_id].revision:
                    raise WishChangedError(item.shift_id)
            await repo.write_locked_wishes(
                volunteer_id,
                [
                    (c.shift_id, None if c.inherit else c.answer, c.inherit)
                    for c in changes
                ],
            )
            current = await snapshot()
        return [current[sid] for sid in ids]


def _draft(shift: Row, version: int, row: Row | None, defaults: dict) -> DraftWish:
    day = oslo_day(shift["starts_at"])
    default = defaults.get((semester_of(day), day.weekday()))
    inherit = row is None or row["inherit"]
    source = default if inherit else row
    answer = source["answer"] if source else None
    # Include even suppressed defaults so undo cannot silently restore a changed default.
    identity = (
        shift["id"],
        shift["group_id"],
        shift["starts_at"],
        shift["ends_at"],
        version,
        row and row["updated_at"],
        default and default["updated_at"],
        inherit,
        answer,
    )
    revision = sha256(repr(identity).encode()).hexdigest()
    return DraftWish(
        shift["id"], WishAnswer(answer) if answer else None, inherit, revision
    )
