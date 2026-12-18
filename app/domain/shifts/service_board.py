"""What a leader sees: the week's board, the pool with training and trial progress, and the week's
suggestions.
"""

from __future__ import annotations

from collections import Counter
from datetime import date, datetime, timedelta

from app.domain.qualifications.tables import PlaceKind, QualificationStatus
from app.domain.shifts.errors import (
    NoLongerAllowedWarning,
    NotPermittedError,
    ShiftWarning,
)
from app.domain.shifts.facts import (
    Facts,
    ancestors,
    descendants,
    full_name,
    oslo_day,
    semester_of,
    span_of,
)
from app.domain.shifts.models import (
    Actor,
    PlacementView,
    PlaceView,
    PoolMember,
    ShiftView,
    TrainingProgress,
    Week,
)
from app.domain.shifts.repository import Row
from app.domain.shifts.rules import (
    Holder,
    check_placement,
    shift_warnings,
    week_bounds,
    week_start,
)
from app.domain.shifts.tables import WeekState, WishAnswer
from app.domain.shifts.service_base import ShiftsServiceBase, _count_wishes, _minutes, _answer_status


class BoardMixin(ShiftsServiceBase):
    async def get_week(self, group_id: int, week: date, actor: Actor) -> Week:
        await self._require_leader(actor, group_id)
        await self._require_enabled(group_id)
        monday = week_start(week)
        shift_rows, members, facts = await self._load_week(group_id, monday)
        pool = await self._build_pool(group_id, monday, shift_rows, members, facts)
        now = self._clock()
        row = await self.repository.week_row(group_id, monday) or {}
        asked: dict[int, list[int]] = {}
        if row.get("state") == WeekState.PUBLISHED and row.get("published_at"):
            for r in await self.repository.requests(
                [s["id"] for s in shift_rows], row["published_at"]
            ):
                asked.setdefault(r["shift_id"], []).append(r["volunteer_id"])
        views = []
        for shift in shift_rows:
            places, holders = [], []
            for place_id, place in facts.places.items():
                if place["shift_id"] != shift["id"]:
                    continue
                kind = PlaceKind(place["place_kind"])
                placement_views = []
                for p in facts.placements:
                    if p["place_id"] != place_id:
                        continue
                    placement_views.append(self._placement_view(facts, shift, p, now))
                    status = facts.qualification(p["volunteer_id"], shift, kind)
                    if not p["absent"] and status is not None:
                        holders.append(Holder(kind, status))
                places.append(PlaceView(place_id, kind, place["position"], placement_views))
            views.append(
                ShiftView(
                    shift_id=shift["id"],
                    group_id=shift["group_id"],
                    title=shift["title"],
                    venue=shift["venue"],
                    starts_at=shift["starts_at"],
                    ends_at=shift["ends_at"],
                    cancelled=shift["cancelled"],
                    places=places,
                    wish_counts=_count_wishes(shift["id"], pool),
                    warnings=shift_warnings(shift["id"], holders) + self._coverage(facts, shift["id"]),
                    requested_by=sorted(
                        set(asked.get(shift["id"], []))
                        - {
                            p["volunteer_id"]
                            for p in facts.placements
                            if p["shift_id"] == shift["id"] and not p["absent"]
                        }
                    ),
                )
            )
        return Week(
            group_id,
            monday,
            WeekState(row.get("state") or WeekState.DRAFT),
            views,
            version=row.get("version", 0),
            changed_after_publish_at=row.get("changed_after_publish_at"),
            changed_after_publish_by=row.get("changed_after_publish_by"),
        )

    def _placement_view(self, facts: Facts, shift: Row, p: Row, now: datetime) -> PlacementView:
        """One person on the board, with what the rules say about them now. Refusals become
        ``NoLongerAllowedWarning``: the placement stays, and the leader sees it must be fixed."""
        check = check_placement(
            facts.placement_facts(
                place_id=p["place_id"],
                volunteer_id=p["volunteer_id"],
                by_leader=True,
                now=now,
                span=span_of(shift, p),
                # Compared with everyone else, not with this placement itself.
                ignore={p["id"]},
            ),
            override=True,
        )
        warnings: list[ShiftWarning] = list(check.warnings)
        if not shift["cancelled"]:
            warnings += [
                NoLongerAllowedWarning(p["place_id"], p["volunteer_id"], refusal)
                for refusal in check.refusals
            ]
        return PlacementView(
            placement_id=p["id"],
            place_id=p["place_id"],
            volunteer_id=p["volunteer_id"],
            name=full_name(p),
            arrives_at=p["arrives_at"],
            leaves_at=p["leaves_at"],
            absent=p["absent"],
            absence_message=p["absence_message"],
            wish=facts.wish(p["volunteer_id"], shift),
            warnings=warnings,
        )

    async def get_pool(self, group_id: int, week: date, actor: Actor) -> list[PoolMember]:
        await self._require_leader(actor, group_id)
        monday = week_start(week)
        shift_rows, members, facts = await self._load_week(group_id, monday)
        return await self._build_pool(group_id, monday, shift_rows, members, facts)

    async def _load_week(
        self, group_id: int, monday: date
    ) -> tuple[list[Row], dict[int, Row], Facts]:
        """The week's shifts, the pool's members, and the facts for both, loaded once."""
        tree = await self._tree()
        settings = await self.repository.settings(group_id) or {}
        pool_groups = descendants(settings.get("pool_group_id") or group_id, tree)
        members: dict[int, Row] = {}
        for row in await self.repository.members(pool_groups, semester_of(monday)):
            # Their own group first, when they have a verv there.
            if row["id"] not in members or row["group_id"] == group_id:
                members[row["id"]] = row
        shift_rows = await self.repository.shifts_between({group_id}, *week_bounds(monday))
        facts = await Facts.load(self.repository, shift_rows, set(members))
        return shift_rows, members, facts

    async def _build_pool(
        self,
        group_id: int,
        monday: date,
        shift_rows: list[Row],
        members: dict[int, Row],
        facts: Facts,
    ) -> list[PoolMember]:
        starts, ends = week_bounds(monday)
        month_starts, _ = week_bounds(monday.replace(day=1))
        _, month_ends = week_bounds(monday + timedelta(days=35))
        month_rows = await self.repository.volunteer_placements(
            set(members), month_starts, month_ends
        )
        chain = set(ancestors(group_id, facts.tree))
        settings = await self.repository.settings(group_id) or {}
        required = settings.get("training_shifts_needed") or 3
        in_training = [
            q
            for q in facts.qualifications
            if q["group_id"] in chain and q["status"] == QualificationStatus.IN_TRAINING.value
        ]
        finished = await self._finished_training_shifts(in_training)
        result = []
        for volunteer_id, row in members.items():
            own = [p for p in month_rows if p["volunteer_id"] == volunteer_id and not p["absent"]]
            this_week = [p for p in own if starts <= p["starts_at"] < ends]
            qualifications: dict[PlaceKind, QualificationStatus] = {}
            for q in facts.qualifications:
                if q["volunteer_id"] == volunteer_id and q["group_id"] in chain:
                    kind, status = PlaceKind(q["place_kind"]), QualificationStatus(q["status"])
                    if qualifications.get(kind) is not QualificationStatus.APPROVED:
                        qualifications[kind] = status
            week_row = facts.weeks_off.get((volunteer_id, monday)) or {}
            week_off = bool(week_row.get("off"))
            wishes = {}
            for shift in shift_rows:
                answer = WishAnswer.CANNOT if week_off else facts.wish(volunteer_id, shift)
                if answer is not None:
                    wishes[shift["id"]] = answer
            result.append(
                PoolMember(
                    volunteer_id=volunteer_id,
                    name=full_name(row),
                    member_of=row["group_id"],
                    qualifications=qualifications,
                    shifts_this_week=len(this_week),
                    shifts_this_month=sum(
                        oslo_day(p["starts_at"]).month == monday.month for p in own
                    ),
                    minutes_this_week=sum(_minutes(p) for p in this_week),
                    busy_days=sorted({oslo_day(p["starts_at"]) for p in this_week}),
                    answer_status=_answer_status(len(wishes), len(shift_rows), week_off),
                    training=[
                        TrainingProgress(
                            PlaceKind(q["place_kind"]),
                            finished.get((volunteer_id, q["place_kind"]), 0),
                            required,
                        )
                        for q in in_training
                        if q["volunteer_id"] == volunteer_id
                    ],
                    wishes=wishes,
                    week_off=week_off,
                    week_note=week_row.get("note"),
                )
            )
        return sorted(result, key=lambda m: (m.member_of != group_id, m.name.casefold()))

    async def _finished_training_shifts(self, in_training: list[Row]) -> dict[tuple[int, str], int]:
        """Finished shifts per volunteer and place kind, since their training started, in the
        group the training is for or a group below it."""
        if not in_training:
            return {}
        now = self._clock()
        since = min(q["created_at"] for q in in_training)
        rows = await self.repository.volunteer_placements(
            {q["volunteer_id"] for q in in_training}, since, now
        )
        tree = await self._tree()
        counts: Counter[tuple[int, str]] = Counter()
        for q in in_training:
            groups = descendants(q["group_id"], tree)
            counts[(q["volunteer_id"], q["place_kind"])] = sum(
                1
                for p in rows
                if p["volunteer_id"] == q["volunteer_id"]
                and p["place_kind"] == q["place_kind"]
                and p["group_id"] in groups
                and not p["absent"]
                and p["starts_at"] >= q["created_at"]
                and (p["leaves_at"] or p["ends_at"]) <= now
            )
        return counts

    async def set_week_off(self, volunteer_id: int, week: date, off: bool, actor: Actor) -> None:
        monday = week_start(week)
        if not await self._leads_volunteer(actor, volunteer_id, monday):
            raise NotPermittedError("Only a leader of the volunteer may agree a week off.")
        await self.repository.set_volunteer_week(volunteer_id, monday, actor.auth_user_id, off=off)
