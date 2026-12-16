"""Shared parts of the shifts service: who may do what, and lookups every part uses.

``ShiftsService`` in ``service.py`` puts the parts together.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterable
from datetime import UTC, date, datetime, time, timedelta

from app.domain.qualifications.tables import PlaceKind
from app.domain.shifts.errors import (
    GroupNotEnabledError,
    NotFoundError,
    NotPermittedError,
    OverlappingShiftError,
    ShiftCancelledError,
    ShiftsError,
    ShiftWarning,
    WeekChangedError,
)
from app.domain.shifts.facts import (
    Facts,
    ancestors,
    descendants,
    oslo_day,
    semester_of,
    verv_semesters,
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
    OSLO,
    TimeSpan,
    coverage_warnings,
    week_start,
)
from app.domain.shifts.tables import WeekState, WishAnswer


class ShiftsServiceBase:
    """Access checks and lookups shared by the parts of the shifts service.

    A change locks in this order, so that two changes never wait for each other: the shifts by
    id, then the volunteers by id (``lock_volunteers``), then the weeks. The facts are read after
    the volunteers are locked, so the rules see what the change before it did.
    """

    def __init__(
        self, repository: ShiftsRepository, clock: Callable[[], datetime] | None = None
    ) -> None:
        self.repository = repository
        self._clock = clock or (lambda: datetime.now(UTC))

    def _today(self) -> date:
        return oslo_day(self._clock())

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

    async def _verv_groups(self, volunteer_id: int, day: date) -> set[int]:
        """The groups where the volunteer holds a verv that counts for ``day``."""
        return await self.repository.member_group_ids(
            volunteer_id, verv_semesters(day, self._today())
        )

    async def _own_groups(self, volunteer_id: int, day: date) -> set[int]:
        """Enabled groups whose own members include the volunteer (their bar, not the wider
        pool), for what volunteers see and take themselves."""
        tree = await self._tree()
        member_of = await self._verv_groups(volunteer_id, day)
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
        member_of = await self._verv_groups(volunteer_id, day)
        return any(set(ancestors(g, tree)) & managed for g in member_of)

    async def _shift_of_place(self, place_id: int, *, lock: bool = False) -> tuple[Row, Row]:
        place = await self.repository.place(place_id)
        if place is None:
            raise NotFoundError("Place", place_id)
        shift = await self.repository.shift(place["shift_id"], lock=lock)
        if lock:
            # Someone may have removed it before the shift was locked.
            place = await self.repository.place(place_id)
        if shift is None or place is None:
            raise NotFoundError("Place", place_id)
        return place, shift

    async def _placement_and_shift(self, placement_id: int, *, lock: bool = False) -> tuple[Row, Row]:
        placement = await self.repository.placement(placement_id)
        if placement is None:
            raise NotFoundError("Placement", placement_id)
        shift = await self.repository.shift(placement["shift_id"], lock=lock)
        if lock:
            # Someone may have moved or removed them before the shift was locked.
            placement = await self.repository.placement(placement_id)
        if shift is None or placement is None or placement["shift_id"] != shift["id"]:
            raise NotFoundError("Placement", placement_id)
        return placement, shift

    async def _lock_shifts(self, shift_ids: Iterable[int]) -> dict[int, Row]:
        rows = {}
        for shift_id in sorted(set(shift_ids)):
            row = await self.repository.shift(shift_id, lock=True)
            if row is None:
                raise NotFoundError("Shift", shift_id)
            rows[shift_id] = row
        return rows

    async def _facts(self, shift: Row, *volunteer_ids: int) -> Facts:
        return await Facts.load(self.repository, [shift], set(volunteer_ids), today=self._today())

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
    ) -> int:
        """Locks the shift's week, refuses if it changed since ``expected_version``, and counts
        the change. A leader's change to a published week is marked "changed after publish".
        Returns the week's new version, for the leader to send with the next change."""
        group_id, monday = shift["group_id"], week_start(oslo_day(shift["starts_at"]))
        row = await self.repository.lock_week(group_id, monday)
        if expected_version is not None and row["version"] != expected_version:
            raise WeekChangedError(row["version"])
        await self.repository.bump_week(
            group_id, monday, actor.auth_user_id if by_leader else None
        )
        # The week is locked until the request ends, so nobody else counts in between.
        return row["version"] + 1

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

    async def leader_home_groups(self, actor: Actor) -> set[int]:
        """The groups where the leader has a verv this semester, so the board opens on their own
        bar. Empty when their account has no volunteer profile or no verv."""
        if actor.auth_user_id is None:
            return set()
        volunteer_id = actor.volunteer_id or await self.repository.volunteer_of_account(
            actor.auth_user_id
        )
        if volunteer_id is None:
            return set()
        return await self.repository.member_group_ids(
            volunteer_id, {semester_of(self._today())}
        )

    async def get_volunteer_access(self, volunteer_id: int, actor: Actor) -> list[GroupRef]:
        """The volunteer's own bars, now or next semester: someone whose verv starts in spring
        sees January's shifts in December. This semester's verv count for the next one too."""
        self._require_self(actor, volunteer_id)
        tree = await self._tree()
        next_semester = _semester_start(_semester_start(self._today()).date() + timedelta(days=200))
        groups = await self._own_groups(volunteer_id, next_semester.date())
        return sorted((GroupRef(g, tree[g][1]) for g in groups), key=lambda g: g.name.casefold())

    async def _request_groups(self, volunteer_id: int, day: date) -> set[int]:
        """Enabled groups where the volunteer may ask for a shift in a published week: their own
        bars, and every other bar whose pool they are in. Someone on trial stays in their own
        bar; a leader may still place them elsewhere."""
        own = await self._own_groups(volunteer_id, day)
        if await self.repository.trials({volunteer_id}):
            return own
        tree = await self._tree()
        member_of = await self._verv_groups(volunteer_id, day)
        pooled = {
            row["group_id"]
            for row in await self.repository.enabled_settings()
            if descendants(row["pool_group_id"] or row["group_id"], tree) & member_of
        }
        return own | pooled

    async def _requests(
        self, shift_rows: list[Row], weeks: dict[tuple[int, date], Row]
    ) -> dict[int, set[int]]:
        """Per shift, who asked for it: "want" set after its week was published. A "want" from
        while the week was planned is a wish the leaders have already seen, not a request waiting
        for an answer. The leader page and the volunteer's free places both use this."""
        published: dict[tuple[int, date], list[int]] = {}
        for shift in shift_rows:
            week = weeks.get(_week_of(shift)) or {}
            if week.get("state") == WeekState.PUBLISHED and week.get("published_at"):
                published.setdefault(_week_of(shift), []).append(shift["id"])
        asked: dict[int, set[int]] = {}
        for r in await self.repository.requests(
            [(ids, weeks[week]["published_at"]) for week, ids in published.items()]
        ):
            asked.setdefault(r["shift_id"], set()).add(r["volunteer_id"])
        return asked

    @staticmethod
    def _may_ask(facts: Facts, volunteer_id: int, shift: Row) -> bool:
        """Whether the volunteer has a qualification, or a trial, for at least one place kind on
        the shift. So nobody asks for a kitchen shift without being a kokk."""
        kinds = {
            PlaceKind(place["place_kind"])
            for place in facts.places.values()
            if place["shift_id"] == shift["id"]
        }
        return any(facts.qualification(volunteer_id, shift, kind) is not None for kind in kinds)

    async def _mark_unpublished(
        self, refusals: list[ShiftsError], seen: dict[int, bool] | None = None
    ) -> None:
        """For a volunteer: marks an overlap with one of their shifts in a draft week, which they
        do not see in their own list."""
        seen = {} if seen is None else seen
        for refusal in refusals:
            if not isinstance(refusal, OverlappingShiftError):
                continue
            if refusal.shift_id not in seen:
                shift = await self.repository.shift(refusal.shift_id)
                key = (
                    (shift["group_id"], week_start(oslo_day(shift["starts_at"]))) if shift else None
                )
                states = await self.repository.week_states({key}) if key else {}
                seen[refusal.shift_id] = key is not None and states.get(key) != WeekState.PUBLISHED
            refusal.unpublished = seen[refusal.shift_id]

    async def _require_own_group(self, volunteer_id: int, shift: Row) -> None:
        """Volunteers act only on shifts in their own groups; leaders may place anyone."""
        if shift["group_id"] not in await self._own_groups(
            volunteer_id, oslo_day(shift["starts_at"])
        ):
            raise NotPermittedError("The shift is not in the volunteer's group.")

    async def _result(
        self, placement_id: int, warnings: list[ShiftWarning], week_version: int
    ) -> PlacementResult:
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
                week_version=week_version,
            ),
            warnings + self._coverage(facts, shift["id"]),
        )

    async def week_version_of_shift(self, shift_id: int, actor: Actor) -> int:
        """The current version of the shift's week, for a change that returns something else."""
        shift = await self.repository.shift(shift_id)
        if shift is None:
            raise NotFoundError("Shift", shift_id)
        await self._require_leader(actor, shift["group_id"])
        row = await self.repository.week_row(
            shift["group_id"], week_start(oslo_day(shift["starts_at"]))
        )
        return (row or {}).get("version", 0)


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
    """The shift's group and the Monday of its week, the key of ``shift_weeks``."""
    return shift["group_id"], week_start(oslo_day(shift["starts_at"]))


def _semester_start(day: date) -> datetime:
    """1 January for spring, 1 July for autumn, the start of counting shifts so far."""
    code = semester_of(day)
    start = date(code // 10, 1 if code % 10 == 1 else 7, 1)
    return datetime.combine(start, time(0), tzinfo=OSLO)
