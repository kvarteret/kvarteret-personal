"""Shared parts of the shifts service: who may do what, and lookups every part uses.

``ShiftsService`` in ``service.py`` puts the parts together.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from datetime import UTC, date, datetime

from app.domain.shifts.errors import (
    GroupNotEnabledError,
    NotFoundError,
    NotPermittedError,
    ShiftCancelledError,
    ShiftWarning,
    WeekChangedError,
)
from app.domain.shifts.facts import (
    Facts,
    ancestors,
    descendants,
    oslo_day,
    semester_of,
)
from app.domain.shifts.models import (
    Actor,
    AnswerStatus,
    GroupRef,
    Placement,
    PlacementResult,
    PoolMember,
    WishCounts,
)
from app.domain.shifts.repository import Row, ShiftsRepository
from app.domain.shifts.rules import (
    TimeSpan,
    coverage_warnings,
    week_start,
)
from app.domain.shifts.tables import WeekState, WishAnswer


class ShiftsServiceBase:
    """Access checks and lookups shared by the parts of the shifts service."""
    def __init__(
        self, repository: ShiftsRepository, clock: Callable[[], datetime] | None = None
    ) -> None:
        self.repository = repository
        self._clock = clock or (lambda: datetime.now(UTC))

    # Access

    async def _tree(self) -> dict[int, tuple[int | None, str]]:
        return await self.repository.group_tree()

    async def _managed(self, actor: Actor) -> set[int] | None:
        """The groups the actor leads, with the groups below them. None: every group (Admin)."""
        if actor.is_admin:
            return None
        if actor.auth_user_id is None:
            return set()
        tree = await self._tree()
        managed: set[int] = set()
        for group_id in await self.repository.managed_group_ids(actor.auth_user_id):
            managed |= descendants(group_id, tree)
        return managed

    async def _leads(self, actor: Actor, group_id: int) -> bool:
        managed = await self._managed(actor)
        return managed is None or group_id in managed

    async def _require_leader(self, actor: Actor, group_id: int) -> None:
        # Permission first, as everywhere: only those who may see a group learn if it exists.
        if not await self._leads(actor, group_id):
            raise NotPermittedError(f"Not a leader of group {group_id}.")
        if group_id not in await self._tree():
            raise NotFoundError("Group", group_id)

    async def _require_enabled(self, group_id: int) -> None:
        settings = await self.repository.settings(group_id)
        if not settings or not settings["enabled"]:
            raise GroupNotEnabledError(group_id)

    async def _own_groups(self, volunteer_id: int, day: date) -> set[int]:
        """Enabled groups whose own members include the volunteer (their bar, not the wider
        pool), for what volunteers see and take themselves."""
        tree = await self._tree()
        member_of = await self.repository.member_group_ids(volunteer_id, semester_of(day))
        enabled = {row["group_id"] for row in await self.repository.enabled_settings()}
        return {g for g in enabled if descendants(g, tree) & member_of}

    def _require_self(self, actor: Actor, volunteer_id: int) -> None:
        if actor.volunteer_id != volunteer_id:
            raise NotPermittedError("A volunteer may only act for themselves.")

    async def _leads_volunteer(self, actor: Actor, volunteer_id: int, day: date) -> bool:
        """Whether the actor leads a group the volunteer belongs to or the group above it."""
        managed = await self._managed(actor)
        if managed is None:
            return True
        tree = await self._tree()
        member_of = await self.repository.member_group_ids(volunteer_id, semester_of(day))
        return any(set(ancestors(g, tree)) & managed for g in member_of)

    async def _shift_of_place(self, place_id: int, *, lock: bool = False) -> tuple[Row, Row]:
        place = await self.repository.place(place_id)
        if place is None:
            raise NotFoundError("Place", place_id)
        shift = await self.repository.shift(place["shift_id"], lock=lock)
        if shift is None:
            raise NotFoundError("Place", place_id)
        return place, shift

    async def _placement_and_shift(self, placement_id: int, *, lock: bool = False) -> tuple[Row, Row]:
        placement = await self.repository.placement(placement_id)
        if placement is None:
            raise NotFoundError("Placement", placement_id)
        shift = await self.repository.shift(placement["shift_id"], lock=lock)
        if shift is None:
            raise NotFoundError("Placement", placement_id)
        return placement, shift

    async def _facts(self, shift: Row, *volunteer_ids: int) -> Facts:
        return await Facts.load(self.repository, [shift], set(volunteer_ids))

    def _coverage(self, facts: Facts, shift_id: int) -> list[ShiftWarning]:
        shift = facts.shifts[shift_id]
        published = facts.week_state(shift) is WeekState.PUBLISHED
        return coverage_warnings(
            TimeSpan(shift_id, shift["starts_at"], shift["ends_at"]),
            facts.coverage(shift_id),
            published=published,
        )

    async def _touch_week(
        self,
        shift: Row,
        actor: Actor,
        *,
        by_leader: bool,
        expected_version: int | None = None,
    ) -> None:
        """Locks the shift's week, refuses if it changed since ``expected_version``, and counts
        the change. A leader's change to a published week is marked "changed after publish"."""
        group_id, monday = shift["group_id"], week_start(oslo_day(shift["starts_at"]))
        row = await self.repository.lock_week(group_id, monday)
        if expected_version is not None and row["version"] != expected_version:
            raise WeekChangedError(row["version"])
        await self.repository.bump_week(
            group_id, monday, actor.auth_user_id if by_leader else None
        )

    # Reading

    async def list_manageable_groups(self, actor: Actor) -> list[GroupRef]:
        tree = await self._tree()
        managed = await self._managed(actor)
        enabled = {row["group_id"] for row in await self.repository.enabled_settings()}
        return sorted(
            (
                GroupRef(group_id, tree[group_id][1])
                for group_id in enabled
                if group_id in tree and (managed is None or group_id in managed)
            ),
            key=lambda g: g.name.casefold(),
        )

    async def get_volunteer_access(self, volunteer_id: int, actor: Actor) -> list[GroupRef]:
        self._require_self(actor, volunteer_id)
        tree = await self._tree()
        groups = await self._own_groups(volunteer_id, oslo_day(self._clock()))
        return sorted((GroupRef(g, tree[g][1]) for g in groups), key=lambda g: g.name.casefold())

    async def _require_own_group(self, volunteer_id: int, shift: Row) -> None:
        """Volunteers act only on shifts in their own groups; leaders may place anyone."""
        if shift["group_id"] not in await self._own_groups(
            volunteer_id, oslo_day(shift["starts_at"])
        ):
            raise NotPermittedError("The shift is not in the volunteer's group.")

    async def _result(self, placement_id: int, warnings: list[ShiftWarning]) -> PlacementResult:
        placement, shift = await self._placement_and_shift(placement_id)
        facts = await self._facts(shift)
        return PlacementResult(
            Placement(
                placement_id,
                placement["place_id"],
                placement["shift_id"],
                placement["volunteer_id"],
                placement["arrives_at"],
                placement["leaves_at"],
                placement["absent"],
            ),
            warnings + self._coverage(facts, shift["id"]),
        )


def _check_open(shift: Row) -> None:
    if shift["cancelled"]:
        raise ShiftCancelledError()


def _count_wishes(shift_id: int, pool: list[PoolMember]) -> WishCounts:
    answers = Counter(member.wishes.get(shift_id) for member in pool)
    return WishCounts(
        want=answers[WishAnswer.WANT],
        can=answers[WishAnswer.CAN],
        cannot=answers[WishAnswer.CANNOT],
        unanswered=answers[None],
    )


def _minutes(placement: Row) -> int:
    starts = placement["arrives_at"] or placement["starts_at"]
    ends = placement["leaves_at"] or placement["ends_at"]
    return int((ends - starts).total_seconds() // 60)


def _answer_status(answered: int, shifts: int, week_off: bool) -> AnswerStatus:
    if week_off or (shifts and answered >= shifts):
        return AnswerStatus.DONE
    return AnswerStatus.STARTED if answered else AnswerStatus.NOT_ANSWERED


def _week_of(shift: Row) -> tuple[int, date]:
    return shift["group_id"], week_start(oslo_day(shift["starts_at"]))
