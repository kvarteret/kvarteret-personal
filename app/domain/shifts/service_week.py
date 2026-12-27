"""A leader's changes to a week: placing and moving people, publishing, copying a week, and places
and cancelled shifts.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Collection
from datetime import UTC, date, datetime, timedelta

from app.domain.qualifications.tables import PlaceKind
from app.domain.shifts.errors import (
    ConfirmationRequiredError,
    InvalidInputError,
    NotFoundError,
    AbsenceApprovalRequiredError,
    NotPermittedError,
    OverlappingShiftError,
    PlaceTakenError,
    WeekChangedError,
    WishChangedError,
    WeekPublishedError,
    WeekStartedError,
)
from app.domain.shifts.facts import (
    Facts,
    oslo_day,
    span_of,
    whole_shift,
)
from app.domain.shifts.models import (
    Actor,
    ApprovalTarget,
    CheckResult,
    PlacementResult,
    Week,
    WeekStatus,
)
from app.domain.shifts.rules import (
    CONFIRMABLE,
    MIN_PLACES,
    OSLO,
    TimeSpan,
    check_place_count,
    check_placement,
    partial_span,
    week_bounds,
    week_start,
)
from app.domain.shifts.tables import WeekState, WishAnswer
from app.domain.shifts.repository import Row
from app.domain.shifts.service_base import _check_open, _week_of
from app.domain.shifts.service_board import BoardMixin


class WeekPlanningMixin(BoardMixin):
    async def list_week_states(
        self, group_id: int, first: date, last: date, actor: Actor
    ) -> list[WeekStatus]:
        """The weeks from ``first`` to ``last`` for the strip at the top of the board."""
        await self._require_leader(actor, group_id)
        first, last = week_start(first), week_start(last)
        if (last - first).days > 7 * 26:
            raise InvalidInputError("last", "at most 26 weeks at a time")
        rows = {r["week_start"]: r for r in await self.repository.week_rows(group_id, first, last)}
        result = []
        monday = first
        while monday <= last:
            row = rows.get(monday) or {}
            result.append(
                WeekStatus(
                    monday,
                    WeekState(row.get("state") or WeekState.DRAFT),
                    row.get("changed_after_publish_at") is not None,
                )
            )
            monday += timedelta(days=7)
        return result

    async def find_helper(self, place_id: int, name: str, actor: Actor) -> list[dict[str, int | str]]:
        _, shift = await self._shift_of_place(place_id)
        await self._require_leader(actor, shift["group_id"])
        await self._require_enabled(shift["group_id"])
        matches = await self.repository.named_helpers(" ".join(name.split()))
        if len(matches) != 1:
            return []
        person = matches[0]
        facts = await self._facts(shift, person["id"])
        check = check_placement(
            facts.placement_facts(
                place_id=place_id, volunteer_id=person["id"], by_leader=True, now=self._clock()
            ),
            override=True,
        )
        if any(not isinstance(r, AbsenceApprovalRequiredError) for r in check.refusals) or facts.in_pool(person["id"], shift):
            return []
        return [{"volunteer_id": person["id"], "name": f"{person['first_name']} {person['last_name']}"}]

    async def check_placement(self, place_id: int, volunteer_id: int, actor: Actor) -> CheckResult:
        _place, shift = await self._shift_of_place(place_id)
        by_leader = await self._leads(actor, shift["group_id"])
        if not by_leader:
            self._require_self(actor, volunteer_id)
            await self._require_own_group(volunteer_id, shift)
        facts = await self._facts(shift, volunteer_id)
        check = check_placement(
            facts.placement_facts(
                place_id=place_id, volunteer_id=volunteer_id, by_leader=by_leader, now=self._clock()
            ),
            override=by_leader,
        )
        if not by_leader:
            await self._mark_unpublished(check.refusals)
        return CheckResult(check.refusals, check.warnings)

    async def approve_simultaneous_work(
        self, group_id: int, target: ApprovalTarget, volunteer_id: int, actor: Actor
    ) -> None:
        """Approve one exception without granting access to either board."""
        await self._require_leader(actor, group_id)
        await self._require_enabled(group_id)
        if actor.auth_user_id is None:
            raise NotPermittedError()
        # No preview by number. The caller must already have the receiving Planner's
        # target details. Missing, mismatched and inaccessible Places look the same.
        try:
            place, shift = await self._shift_of_place(target.place_id, lock=True)
        except NotFoundError:
            raise NotPermittedError() from None
        await self.repository.lock_volunteers({volunteer_id})
        facts = await self._facts(shift, volunteer_id)
        matches = {
            a["placement_id"]
            for a in facts.simultaneous_absences(volunteer_id, shift, whole_shift(shift))
            if group_id in (shift["group_id"], a["group_id"])
        }
        if not matches:
            raise NotPermittedError()
        week = await self.repository.lock_week(*_week_of(shift))
        current = ApprovalTarget(
            shift["group_id"], facts.tree[shift["group_id"]][1], shift["id"],
            shift["starts_at"], shift["ends_at"], place["id"], place["position"],
            PlaceKind(place["place_kind"]), week["version"],
        )
        if (
            current != target or shift["cancelled"] or self._clock() >= shift["ends_at"]
            or any(p["place_id"] == target.place_id and not p["absent"] for p in facts.placements)
            or facts.absent_from(volunteer_id, shift["id"])
        ):
            raise NotPermittedError()
        await self._require_enabled(shift["group_id"])
        for absence_id in matches:
            await self.repository.approve_absence(absence_id, target.place_id, actor.auth_user_id)

    # Placing

    async def place_volunteer(
        self,
        place_id: int,
        volunteer_id: int,
        actor: Actor,
        *,
        override: bool = False,
        from_suggestion: bool = False,
        from_ask: bool = False,
        ask_revision: str | None = None,
        expected_version: int | None = None,
    ) -> PlacementResult:
        _place, shift = await self._shift_of_place(place_id, lock=True)
        await self._require_enabled(shift["group_id"])
        by_leader = await self._leads(actor, shift["group_id"])
        if not by_leader:
            self._require_self(actor, volunteer_id)
            await self._require_own_group(volunteer_id, shift)
        if await self.repository.volunteer(volunteer_id) is None:
            raise NotFoundError("Volunteer", volunteer_id)
        await self.repository.lock_volunteers({volunteer_id})
        facts = await self._facts(shift, volunteer_id)
        from_ask = from_ask or ask_revision is not None
        if from_ask or from_suggestion:
            if not by_leader or (from_suggestion and override):
                raise NotPermittedError()
            if from_suggestion and facts.simultaneous_absences(volunteer_id, shift, whole_shift(shift)):
                raise WishChangedError(shift["id"])
            # Withdrawal locks this same Shift and does not change the Week version.
            # A manual Ask choice still depends on that Ask when confirming an override.
            if from_ask or facts.week_state(shift) == WeekState.PUBLISHED:
                weeks = await self.repository.weeks_of({_week_of(shift)})
                asked = await self._requests([shift], weeks)
                current = asked.get(shift["id"], {}).get(volunteer_id)
                if current is None or (ask_revision is not None and current != ask_revision):
                    raise WishChangedError(shift["id"])
            elif facts.wish(volunteer_id, shift) not in (WishAnswer.CAN, WishAnswer.WANT):
                raise WishChangedError(shift["id"])
        placement_facts = facts.placement_facts(
            place_id=place_id, volunteer_id=volunteer_id, by_leader=by_leader, now=self._clock()
        )
        check = check_placement(placement_facts, override=override and by_leader)
        if check.refusals:
            # A leader sees every reason a leader may confirm, and confirms with ``override``.
            if by_leader and check.only_confirmable():
                raise ConfirmationRequiredError(check.refusals)
            fixed = [r for r in check.refusals if not isinstance(r, CONFIRMABLE)]
            if not by_leader:
                await self._mark_unpublished(check.refusals)
            raise (fixed if by_leader and fixed else check.refusals)[0]
        version = await self._touch_week(
            shift, actor, by_leader=by_leader, expected_version=expected_version
        )
        await self._remove_absent_holders(facts, place_id, placement_facts.span)
        placement_id = await self.repository.insert_placement(
            place_id, volunteer_id, actor.auth_user_id
        )
        if not by_leader and facts.wish(volunteer_id, shift) is not WishAnswer.WANT:
            # Taking the place yourself replaces an earlier "cannot". Not "want", which in a
            # published week means asking for the shift.
            await self.repository.set_wish(
                volunteer_id, shift["id"], WishAnswer.CAN.value, published=True,
                prior=facts.wish(volunteer_id, shift),
            )
        return await self._result(placement_id, check.warnings, version)

    async def _remove_absent_holders(
        self, facts: Facts, place_id: int, span: TimeSpan, ignore: Collection[int] = ()
    ) -> None:
        """An absent holder stays responsible until someone takes the place, and is then removed."""
        shift = facts.shifts[facts.places[place_id]["shift_id"]]
        await self.repository.delete_placements(
            [
                p["id"]
                for p in facts.placements
                if p["place_id"] == place_id
                and p["absent"]
                and p["id"] not in ignore
                and span_of(shift, p).overlaps(span)
            ]
        )

    async def remove_placement(
        self, placement_id: int, actor: Actor, *, expected_version: int | None = None
    ) -> int:
        """Returns the week's new version."""
        _placement, shift = await self._placement_and_shift(placement_id, lock=True)
        await self._require_leader(actor, shift["group_id"])
        version = await self._touch_week(
            shift, actor, by_leader=True, expected_version=expected_version
        )
        await self.repository.delete_placements([placement_id])
        return version

    async def move_placement(
        self,
        placement_id: int,
        target_place_id: int,
        actor: Actor,
        *,
        exchange: bool = False,
        override: bool = False,
        expected_version: int | None = None,
    ) -> PlacementResult:
        """Moves someone to another place, or swaps them with the one person there. Like placing,
        the leader confirms with ``override`` what the rules refuse about the person (for either
        of the two when swapping); time clashes and the age limit still refuse."""
        _placement, shift = await self._placement_and_shift(placement_id)
        await self._require_leader(actor, shift["group_id"])
        _target, target_shift = await self._shift_of_place(target_place_id)
        await self._require_leader(actor, target_shift["group_id"])
        locked = await self._lock_shifts([shift["id"], target_shift["id"]])
        shift, target_shift = locked[shift["id"]], locked[target_shift["id"]]
        # Someone may have moved or removed them before the shifts were locked.
        placement = await self.repository.placement(placement_id)
        if placement is None or placement["shift_id"] != shift["id"]:
            raise NotFoundError("Placement", placement_id)
        if await self.repository.place(target_place_id) is None:
            raise NotFoundError("Place", target_place_id)
        moved = {placement["volunteer_id"]}
        if exchange:
            moved |= {
                p["volunteer_id"]
                for p in await self.repository.placements_on_shifts([target_shift["id"]])
                if p["place_id"] == target_place_id
            }
        await self.repository.lock_volunteers(moved)
        facts = await Facts.load(
            self.repository,
            [shift] if shift["id"] == target_shift["id"] else [shift, target_shift],
            {placement["volunteer_id"]},
            today=self._today(),
        )
        now = self._clock()
        others = [
            p for p in facts.placements if p["place_id"] == target_place_id and not p["absent"]
        ]
        swap = others[0] if exchange and len(others) == 1 else None
        ignore = {placement_id} | ({swap["id"]} if swap else set())
        check = check_placement(
            facts.placement_facts(
                place_id=target_place_id,
                volunteer_id=placement["volunteer_id"],
                by_leader=True,
                now=now,
                ignore=ignore,
            ),
            override=override,
        )
        refusals = list(check.refusals)
        if swap is not None:
            back = check_placement(
                facts.placement_facts(
                    place_id=placement["place_id"],
                    volunteer_id=swap["volunteer_id"],
                    by_leader=True,
                    now=now,
                    ignore=ignore,
                ),
                override=override,
            )
            refusals += back.refusals
        if refusals:
            fixed = [r for r in refusals if not isinstance(r, CONFIRMABLE)]
            if not fixed:
                raise ConfirmationRequiredError(refusals)
            raise fixed[0]
        for group_id, monday in sorted({_week_of(shift), _week_of(target_shift)}):
            await self.repository.lock_week(group_id, monday)
        # The version is the moved placement's own week, the one the leader is looking at.
        version = await self._touch_week(
            shift, actor, by_leader=True, expected_version=expected_version
        )
        if _week_of(target_shift) != _week_of(shift):
            await self._touch_week(target_shift, actor, by_leader=True)
        if not placement["absent"]:
            await self._remove_absent_holders(
                facts, target_place_id, whole_shift(target_shift), ignore
            )
        if swap is not None:
            await self._remove_absent_holders(
                facts, placement["place_id"], whole_shift(shift), ignore
            )
            await self.repository.update_placement(
                swap["id"], place_id=placement["place_id"], arrives_at=None, leaves_at=None
            )
        if placement["absent"]:
            await self.repository.revise_absence(
                placement_id, target_shift, target_shift["starts_at"], target_shift["ends_at"]
            )
        # Partial times belong to the old place's shift, so they are cleared.
        await self.repository.update_placement(
            placement_id, place_id=target_place_id, arrives_at=None, leaves_at=None
        )
        return await self._result(placement_id, check.warnings, version)

    async def set_placement_times(
        self,
        placement_id: int,
        arrives_at: datetime | None,
        leaves_at: datetime | None,
        actor: Actor,
        *,
        expected_version: int | None = None,
    ) -> PlacementResult:
        placement, shift = await self._placement_and_shift(placement_id, lock=True)
        await self._require_leader(actor, shift["group_id"])
        span = partial_span(
            TimeSpan(shift["id"], shift["starts_at"], shift["ends_at"]), arrives_at, leaves_at
        )
        await self.repository.lock_volunteers({placement["volunteer_id"]})
        facts = await self._facts(shift, placement["volunteer_id"])
        check = check_placement(
            facts.placement_facts(
                place_id=placement["place_id"],
                volunteer_id=placement["volunteer_id"],
                by_leader=True,
                now=self._clock(),
                span=span,
                ignore={placement_id},
            ),
            override=True,
        )
        # Only the time rules can refuse here; the person is already placed.
        time_refusals = [
            r for r in check.refusals if isinstance(r, PlaceTakenError | OverlappingShiftError | AbsenceApprovalRequiredError)
        ]
        if time_refusals:
            raise time_refusals[0]
        version = await self._touch_week(
            shift, actor, by_leader=True, expected_version=expected_version
        )
        if placement["absent"]:
            await self.repository.revise_absence(placement_id, shift, span.starts_at, span.ends_at)
        await self.repository.update_placement(
            placement_id, arrives_at=arrives_at, leaves_at=leaves_at
        )
        return await self._result(placement_id, check.warnings, version)

    async def publish_week(
        self, group_id: int, week: date, actor: Actor, *, expected_version: int | None = None
    ) -> WeekStatus:
        await self._require_leader(actor, group_id)
        await self._require_enabled(group_id)
        return await self._set_state(
            group_id, week_start(week), WeekState.PUBLISHED, expected_version
        )

    async def unpublish_week(
        self, group_id: int, week: date, actor: Actor, *, expected_version: int | None = None
    ) -> WeekStatus:
        await self._require_leader(actor, group_id)
        monday = week_start(week)
        if self._today() >= monday:
            raise WeekStartedError()
        return await self._set_state(group_id, monday, WeekState.DRAFT, expected_version)

    async def _set_state(
        self, group_id: int, monday: date, state: WeekState, expected_version: int | None
    ) -> WeekStatus:
        row = await self.repository.lock_week(group_id, monday)
        if expected_version is not None and row["version"] != expected_version:
            raise WeekChangedError(row["version"])
        await self.repository.set_week_state(group_id, monday, state.value)
        await self.repository.bump_week(group_id, monday, None)
        return WeekStatus(monday, state, changed_after_publish=False, version=row["version"] + 1)

    async def copy_week(
        self,
        group_id: int,
        from_week: date,
        to_week: date,
        actor: Actor,
        *,
        expected_version: int | None = None,
    ) -> Week:
        """Copies who works where from one week to the matching shifts of another draft week.

        Shifts match when they come from the same template on the same weekday. The shift gets as
        many places of each kind as the one copied from. A placement is copied, with its times,
        only when a place is free and the rules allow it; the rest stay free.
        """
        await self._require_leader(actor, group_id)
        await self._require_enabled(group_id)
        source, target = week_start(from_week), week_start(to_week)
        source_shifts = await self.repository.shifts_between({group_id}, *week_bounds(source))
        locked = await self._lock_shifts(
            s["id"] for s in await self.repository.shifts_between({group_id}, *week_bounds(target))
        )
        target_shifts = list(locked.values())
        source_facts = await Facts.load(self.repository, source_shifts, set(), today=self._today())
        await self.repository.lock_volunteers(
            {p["volunteer_id"] for p in source_facts.placements if not p["absent"]}
        )
        week_row = await self.repository.lock_week(group_id, target)
        if week_row["state"] == WeekState.PUBLISHED:
            raise WeekPublishedError()
        if expected_version is not None and week_row["version"] != expected_version:
            raise WeekChangedError(week_row["version"])
        by_key = {
            (s["template_id"], oslo_day(s["starts_at"]).weekday()): s
            for s in target_shifts
            if s["template_id"] is not None and not s["cancelled"]
        }
        for shift in source_shifts:
            match = by_key.get((shift["template_id"], oslo_day(shift["starts_at"]).weekday()))
            if match is not None:
                await self._copy_shift(source_facts, shift, match, actor)
        await self.repository.bump_week(group_id, target, actor.auth_user_id)
        return await self.get_week(group_id, target, actor)

    async def _copy_shift(self, source: Facts, shift: Row, target: Row, actor: Actor) -> None:
        places = [p for p in source.places.values() if p["shift_id"] == shift["id"]]
        target_places = await self._copy_place_count(places, target["id"])
        taken = {
            p["place_id"]
            for p in await self.repository.placements_on_shifts([target["id"]])
            if not p["absent"]
        }
        now = self._clock()
        for place in places:
            free = [
                t
                for t in target_places
                if t["place_kind"] == place["place_kind"] and t["id"] not in taken
            ]
            if not free:
                continue
            # The same place when it is free, or else the first one that is.
            place_id = min(
                free, key=lambda t: (t["position"] != place["position"], t["position"])
            )["id"]
            for p in source.placements:
                if p["place_id"] != place["id"] or p["absent"]:
                    continue
                arrives_at, leaves_at = _copied_times(p, shift, target)
                span = partial_span(whole_shift(target), arrives_at, leaves_at)
                facts = await self._facts(target, p["volunteer_id"])
                check = check_placement(
                    facts.placement_facts(
                        place_id=place_id,
                        volunteer_id=p["volunteer_id"],
                        by_leader=True,
                        now=now,
                        span=span,
                    )
                )
                if check.refusals:
                    continue
                await self._remove_absent_holders(facts, place_id, span)
                await self.repository.insert_placement(
                    place_id,
                    p["volunteer_id"],
                    actor.auth_user_id,
                    arrives_at=arrives_at,
                    leaves_at=leaves_at,
                )
                taken.add(place_id)

    async def _copy_place_count(self, places: list[Row], target_id: int) -> list[Row]:
        """Gives the target shift as many places of each kind as ``places`` has. Only a place
        nobody is on is removed, and a shift keeps at least ``MIN_PLACES``. Returns the target's
        places."""
        wanted = Counter(p["place_kind"] for p in places)
        target_places = await self.repository.places([target_id])
        have = Counter(p["place_kind"] for p in target_places)
        for kind, count in wanted.items():
            for _ in range(count - have[kind]):
                await self.repository.add_place(target_id, kind)
                have[kind] += 1
        held = {p["place_id"] for p in await self.repository.placements_on_shifts([target_id])}
        for place in reversed(target_places):
            kind = place["place_kind"]
            if (
                place["id"] not in held
                and have[kind] > wanted[kind]
                and have.total() > MIN_PLACES
            ):
                await self.repository.delete_place(place["id"])
                have[kind] -= 1
        return await self.repository.places([target_id])

    async def add_place(
        self,
        shift_id: int,
        place_kind: PlaceKind,
        actor: Actor,
        *,
        expected_version: int | None = None,
    ) -> int:
        shift = await self.repository.shift(shift_id, lock=True)
        if shift is None:
            raise NotFoundError("Shift", shift_id)
        await self._require_leader(actor, shift["group_id"])
        _check_open(shift)
        await self._touch_week(shift, actor, by_leader=True, expected_version=expected_version)
        return await self.repository.add_place(shift_id, PlaceKind(place_kind).value)

    async def remove_place(
        self, place_id: int, actor: Actor, *, expected_version: int | None = None
    ) -> int:
        """Returns the week's new version."""
        _place, shift = await self._shift_of_place(place_id, lock=True)
        await self._require_leader(actor, shift["group_id"])
        _check_open(shift)
        facts = await self._facts(shift)
        if any(p["place_id"] == place_id and not p["absent"] for p in facts.placements):
            raise PlaceTakenError()
        check_place_count(sum(1 for p in facts.places.values() if p["shift_id"] == shift["id"]) - 1)
        version = await self._touch_week(
            shift, actor, by_leader=True, expected_version=expected_version
        )
        await self.repository.delete_place(place_id)
        return version

    async def cancel_shift(
        self, shift_id: int, actor: Actor, *, expected_version: int | None = None
    ) -> int:
        """Returns the week's new version."""
        shift = await self.repository.shift(shift_id, lock=True)
        if shift is None:
            raise NotFoundError("Shift", shift_id)
        await self._require_leader(actor, shift["group_id"])
        version = await self._touch_week(
            shift, actor, by_leader=True, expected_version=expected_version
        )
        await self.repository.cancel_shift(shift_id)
        return version


def _copied_times(
    placement: Row, source: Row, target: Row
) -> tuple[datetime | None, datetime | None]:
    """When the person arrives and leaves, by the same clock times on the target's day. The whole
    shift when the target has other hours and the times don't fit in it."""
    days = oslo_day(target["starts_at"]) - oslo_day(source["starts_at"])

    def moved(moment: datetime | None) -> datetime | None:
        # Added to the Oslo clock, so a week with a clock change keeps the time of day.
        return moment and (moment.astimezone(OSLO) + days).astimezone(UTC)

    arrives_at, leaves_at = moved(placement["arrives_at"]), moved(placement["leaves_at"])
    if arrives_at is not None and arrives_at <= target["starts_at"]:
        arrives_at = None
    if leaves_at is not None and leaves_at >= target["ends_at"]:
        leaves_at = None
    if (arrives_at or target["starts_at"]) >= (leaves_at or target["ends_at"]):
        return None, None
    return arrives_at, leaves_at
