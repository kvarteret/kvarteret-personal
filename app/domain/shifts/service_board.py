"""What a leader sees: the week's board, the pool with training and trial progress, and the week's
suggestions.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from datetime import date, datetime, timedelta

from app.domain.qualifications.tables import PlaceKind, QualificationStatus
from app.domain.shifts.errors import (
    NoLongerAllowedWarning,
    NotPermittedError,
    Severity,
    ShiftWarning,
    severity,
)
from app.domain.shifts.facts import (
    whole_shift,
    Facts,
    ancestors,
    descendants,
    full_name,
    oslo_day,
    semester_of,
    verv_semesters,
    span_of,
)
from app.domain.shifts.models import (
    Actor,
    PlacementView,
    PlaceView,
    PoolMember,
    ShiftView,
    Suggestion,
    TrainingProgress,
    TrialInfo,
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
from app.domain.shifts.suggest import (
    EnginePlace,
    EngineVolunteer,
    Preference,
    solve_placements,
)
from app.domain.shifts.tables import WeekState, WishAnswer
from app.domain.shifts.service_base import ShiftsServiceBase, _count_wishes, _minutes, _answer_status, _semester_start


class BoardMixin(ShiftsServiceBase):
    async def get_week(self, group_id: int, week: date, actor: Actor) -> Week:
        await self._require_leader(actor, group_id)
        await self._require_enabled(group_id)
        monday = week_start(week)
        shift_rows, members, facts = await self._load_week(group_id, monday)
        pool = await self._build_pool(group_id, monday, shift_rows, members, facts)
        now = self._clock()
        row = await self.repository.week_row(group_id, monday) or {}
        asked = await self._requests(shift_rows, {(group_id, monday): row})
        # Board access can be inherited. Only current Planners of this Group see reasons.
        roles = self._absence_planner_roles.get(group_id, set())
        show_reasons = (
            actor.auth_user_id is not None
            and bool(roles)
            and any(p["absence_message"] for p in facts.placements)
            and await self.repository.holds_current_role(
                actor.auth_user_id, group_id, semester_of(oslo_day(now)), roles
            )
        )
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
                    placement_views.append(
                        self._placement_view(facts, shift, p, now, show_reasons=show_reasons)
                    )
                    status = facts.qualification(p["volunteer_id"], shift, kind)
                    approved, trains = facts.approved_and_trains(p["volunteer_id"], shift)
                    # An approved skiftleder counts on any place, also one they aren't qualified for.
                    if not p["absent"] and (
                        status is not None or PlaceKind.SKIFTLEDER in approved
                    ):
                        holders.append(Holder(kind, status, approved, trains))
                places.append(PlaceView(place_id, kind, place["position"], placement_views))
            placed = {
                p["volunteer_id"] for p in facts.placements
                if p["shift_id"] == shift["id"] and not p["absent"]
            }
            requests = {
                vid: revision for vid, revision in asked.get(shift["id"], {}).items()
                if vid not in placed
            }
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
                    # Nobody works a cancelled shift, so there is nothing to warn about.
                    warnings=[]
                    if shift["cancelled"]
                    else shift_warnings(shift["id"], holders) + self._coverage(facts, shift["id"]),
                    previous_wishes=sorted(
                        m.volunteer_id for m in pool
                        if row.get("state") == WeekState.PUBLISHED
                        and not m.week_off
                        and facts.had_positive_wish(m.volunteer_id, shift)
                        and m.volunteer_id not in asked.get(shift["id"], {})
                        and not facts.absent_from(m.volunteer_id, shift["id"])
                        and not any(p["volunteer_id"] == m.volunteer_id and p["shift_id"] == shift["id"]
                                    for p in facts.placements)
                    ),
                    requested_by=sorted(requests),
                    ask_revisions=requests,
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

    def _placement_view(
        self, facts: Facts, shift: Row, p: Row, now: datetime, *, show_reasons: bool
    ) -> PlacementView:
        """One person on the board, with what the rules say about them now. Refusals become
        ``NoLongerAllowedWarning``: the placement stays, and the leader sees it must be fixed."""
        warnings: list[ShiftWarning] = []
        if not shift["cancelled"]:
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
            warnings = check.warnings + [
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
            absence_message=p["absence_message"] if show_reasons and p["absent"] else None,
            wish=facts.wish(p["volunteer_id"], shift),
            warnings=warnings,
        )

    async def get_pool(self, group_id: int, week: date, actor: Actor) -> list[PoolMember]:
        await self._require_leader(actor, group_id)
        await self._require_enabled(group_id)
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
        for row in await self.repository.members(
            pool_groups, verv_semesters(monday, self._today())
        ):
            # Their own group first, when they have a verv there.
            if row["id"] not in members or row["group_id"] == group_id:
                members[row["id"]] = row
        shift_rows = await self.repository.shifts_between({group_id}, *week_bounds(monday))
        facts = await Facts.load(
            self.repository,
            shift_rows,
            set(members),
            today=self._today(),
            board=(group_id, monday),
        )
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
        trials = await self._trial_info(members, facts)
        # Volunteers aren't asked about a cancelled shift, so it isn't missing an answer.
        open_shifts = {s["id"] for s in shift_rows if not s["cancelled"]}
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
                    member_of_name=facts.tree[row["group_id"]][1],
                    qualifications=qualifications,
                    shifts_this_week=len(this_week),
                    shifts_this_month=sum(
                        oslo_day(p["starts_at"]).month == monday.month for p in own
                    ),
                    minutes_this_week=sum(_minutes(p) for p in this_week),
                    busy_days=sorted({oslo_day(p["starts_at"]) for p in this_week}),
                    answer_status=_answer_status(
                        len(wishes.keys() & open_shifts), len(open_shifts), week_off
                    ),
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
                    trial=trials.get(volunteer_id),
                    missing_courses=list(
                        facts.missing_courses(
                            volunteer_id, {"group_id": group_id, "starts_at": starts}
                        )
                    ),
                    trains=sorted(
                        facts.approved_and_trains(volunteer_id, {"group_id": group_id})[1],
                        key=lambda kind: kind.value,
                    ),
                    approved_above=sorted(
                        {
                            PlaceKind(q["place_kind"])
                            for q in facts.qualifications
                            if q["volunteer_id"] == volunteer_id
                            and q["group_id"] in chain - {group_id}
                            and q["status"] == QualificationStatus.APPROVED.value
                        },
                        key=lambda kind: kind.value,
                    ),
                )
            )
        # People on trial first: a leader must give them a trial shift.
        return sorted(
            result,
            key=lambda m: (m.trial is None, m.member_of != group_id, m.name.casefold()),
        )

    async def _trial_info(self, members: dict[int, Row], facts: Facts) -> dict[int, TrialInfo]:
        """For pool members on trial: when the trial ends and whether they have a trial shift."""
        on_trial = {v: facts.trials[v][0] for v in members if facts.trials.get(v)}
        if not on_trial:
            return {}
        since = min(t["trial_started_at"] or t["trial_ends_at"] for t in on_trial.values())
        until = max(t["trial_ends_at"] for t in on_trial.values())
        rows = await self.repository.volunteer_placements(
            set(on_trial), since - timedelta(days=1), until + timedelta(days=1)
        )
        return {
            volunteer_id: TrialInfo(
                ends_on=oslo_day(trial["trial_ends_at"]),
                has_trial_shift=any(
                    p["volunteer_id"] == volunteer_id
                    and not p["absent"]
                    and p["starts_at"] >= (trial["trial_started_at"] or since)
                    for p in rows
                ),
            )
            for volunteer_id, trial in on_trial.items()
        }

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

    # Suggesting

    async def suggest_placements(self, group_id: int, week: date, actor: Actor) -> list[Suggestion]:
        """Who the engine suggests for the week's free places. Nothing is placed: the leader
        accepts or discards each suggestion.

        Training shifts come first: someone in training is suggested together with someone who
        takes trainees for their place kind. Then the engine fills the rest. A suggestion is
        offered only when the rules allow it without a red warning, and only to volunteers who
        answered want or can. Nobody gets more than one shift that week, counting what they
        already have. Only the bar's own people are suggested, never people from other bars.
        People on trial are left out: a leader picks their trial shift.
        """
        await self._require_leader(actor, group_id)
        await self._require_enabled(group_id)
        monday = week_start(week)
        shift_rows, members, facts = await self._load_week(group_id, monday)
        state = await self.repository.week_row(group_id, monday) or {}
        asked = await self._requests(shift_rows, {(group_id, monday): state})
        now = self._clock()
        open_shifts = {
            s["id"]: s for s in shift_rows if not s["cancelled"] and s["starts_at"] > now
        }
        free = [
            (place_id, place)
            for place_id, place in facts.places.items()
            if place["shift_id"] in open_shifts
            and not any(p["place_id"] == place_id and not p["absent"] for p in facts.placements)
        ]
        # Only the bar's own people: a leader may place someone from another bar by hand, but
        # the engine never suggests them.
        own_groups = descendants(group_id, facts.tree)
        candidates = sorted(
            v
            for v, row in members.items()
            if row["group_id"] in own_groups and not facts.trials.get(v)
        )
        week_starts, week_ends = week_bounds(monday)
        # Shifts this semester before the week, planned ones included, so a week planned ahead
        # (even in the next semester) still spreads shifts fairly.
        so_far = Counter(
            p["volunteer_id"]
            for p in await self.repository.volunteer_placements(
                set(candidates), _semester_start(monday), week_starts
            )
            if not p["absent"]
        )
        this_week = Counter(
            p["volunteer_id"]
            for p in facts.nearby
            if not p["absent"] and week_starts <= p["starts_at"] < week_ends
        )
        def answer_for(volunteer_id: int, shift: Row) -> WishAnswer | None:
            if state.get("state") == WeekState.PUBLISHED and volunteer_id not in asked.get(shift["id"], {}):
                return None
            answer = None if facts.week_off(volunteer_id, shift) else facts.wish(volunteer_id, shift)
            return answer if answer in (WishAnswer.WANT, WishAnswer.CAN) else None

        def reported_absent(volunteer_id: int, shift: Row) -> bool:
            """They said they cannot come to this shift, or to one at the same time."""
            if facts.absent_from(volunteer_id, shift["id"]) or facts.simultaneous_absences(
                volunteer_id, shift, whole_shift(shift)
            ):
                return True
            return any(
                p["volunteer_id"] == volunteer_id and p["absent"] and p["shift_id"] == shift["id"]
                for p in facts.placements
            ) or any(
                p["volunteer_id"] == volunteer_id
                and p["absent"]
                and p["starts_at"] < shift["ends_at"]
                and shift["starts_at"] < p["ends_at"]
                for p in facts.nearby
            )

        def fits(place_id: int, volunteer_id: int) -> bool:
            # Someone off sick is never suggested for the place they left, nor for another shift
            # at the same time.
            if reported_absent(volunteer_id, open_shifts[facts.places[place_id]["shift_id"]]):
                return False
            check = check_placement(
                facts.placement_facts(
                    place_id=place_id, volunteer_id=volunteer_id, by_leader=True, now=now
                )
            )
            return not check.refusals and not any(
                severity(w) is Severity.PROBLEM for w in check.warnings
            )

        def free_this_week(volunteer_id: int) -> bool:
            return this_week[volunteer_id] == 0 and volunteer_id not in taken

        def order(shift: Row) -> Callable[[int], tuple[int, int, int]]:
            # want before can, then fewer shifts so far, then a stable order
            return lambda v: (answer_for(v, shift) is not WishAnswer.WANT, so_far[v], v)

        def suggest(place_id: int, volunteer_id: int, shift: Row, role: str | None) -> None:
            answer = answer_for(volunteer_id, shift)
            assert answer is not None
            result.append(
                Suggestion(
                    place_id, shift["id"], volunteer_id, answer, so_far[volunteer_id], role,
                    ask_revision=asked.get(shift["id"], {}).get(volunteer_id),
                )
            )
            taken.add(volunteer_id)
            filled.add(place_id)

        result: list[Suggestion] = []
        taken: set[int] = set()
        filled: set[int] = set()

        # 1. Training shifts first: a leader has put these people in training on purpose. A
        # trainee goes on a free place of their kind only together with someone who takes
        # trainees for that kind: already on the shift, or suggested on another free place of it
        # (for a skiftleder in training, an ordinary place). Never a trainee alone.
        for shift in sorted(open_shifts.values(), key=lambda row: row["starts_at"]):
            here = [pid for pid, place in free if place["shift_id"] == shift["id"]]
            holders = [
                p["volunteer_id"]
                for p in facts.placements
                if p["shift_id"] == shift["id"] and not p["absent"]
            ]
            trained: set[PlaceKind] = set()
            for holder in holders:
                trained |= facts.approved_and_trains(holder, shift)[1]
            for kind in (PlaceKind.SKIFTLEDER, PlaceKind.SKJENKER, PlaceKind.KOKK):
                kind_places = [
                    pid for pid in here if facts.places[pid]["place_kind"] == kind.value
                ]
                trainees = sorted(
                    (
                        v
                        for v in candidates
                        if free_this_week(v)
                        and answer_for(v, shift)
                        and facts.qualification(v, shift, kind) is QualificationStatus.IN_TRAINING
                    ),
                    key=order(shift),
                )
                for trainee in trainees:
                    trainee_place = next(
                        (pid for pid in kind_places if pid not in filled and fits(pid, trainee)),
                        None,
                    )
                    if trainee_place is None:
                        continue
                    if kind in trained:
                        suggest(trainee_place, trainee, shift, "trainee")
                        break
                    trainer_places = sorted(
                        (
                            pid
                            for pid in here
                            if pid not in filled
                            and pid != trainee_place
                            and not (
                                kind is PlaceKind.SKIFTLEDER
                                and facts.places[pid]["place_kind"] == kind.value
                            )
                        ),
                        # A new member is best trained by the skiftleder of the shift.
                        key=lambda pid: facts.places[pid]["place_kind"]
                        != PlaceKind.SKIFTLEDER.value,
                    )
                    pair = next(
                        (
                            (trainer, pid)
                            for trainer in sorted(candidates, key=order(shift))
                            if trainer != trainee
                            and free_this_week(trainer)
                            and answer_for(trainer, shift)
                            and kind in facts.approved_and_trains(trainer, shift)[1]
                            for pid in trainer_places
                            if fits(pid, trainer)
                        ),
                        None,
                    )
                    if pair is None:
                        continue
                    suggest(trainee_place, trainee, shift, "trainee")
                    suggest(pair[1], pair[0], shift, "trainer")
                    trained |= facts.approved_and_trains(pair[0], shift)[1]
                    break

        # 2. The other free places, by the engine. People in training get their place kind only
        # through a training pair above.
        places: list[EnginePlace] = []
        allowed: set[tuple[int, int]] = set()
        wishes: dict[tuple[int, int], Preference] = {}
        for place_id, place in free:
            if place_id in filled:
                continue
            shift = open_shifts[place["shift_id"]]
            kind = PlaceKind(place["place_kind"])
            places.append(
                EnginePlace(
                    place_id,
                    shift["id"],
                    oslo_day(shift["starts_at"]),
                    priority=1 if kind is PlaceKind.SKIFTLEDER else 0,
                )
            )
            for volunteer_id in candidates:
                answer = answer_for(volunteer_id, shift)
                if answer is None or volunteer_id in taken:
                    continue
                if facts.qualification(volunteer_id, shift, kind) is QualificationStatus.IN_TRAINING:
                    continue
                if not fits(place_id, volunteer_id):
                    continue
                allowed.add((place_id, volunteer_id))
                wishes[(shift["id"], volunteer_id)] = Preference(answer.value)
        volunteers = [
            EngineVolunteer(
                volunteer_id,
                capacity=1 if free_this_week(volunteer_id) else 0,
                shifts_so_far=so_far[volunteer_id],
            )
            for volunteer_id in candidates
        ]
        for place_id, volunteer_id in solve_placements(places, volunteers, allowed, wishes):
            shift_id = facts.places[place_id]["shift_id"]
            result.append(
                Suggestion(
                    place_id,
                    shift_id,
                    volunteer_id,
                    WishAnswer(wishes[(shift_id, volunteer_id)].value),
                    so_far[volunteer_id],
                    ask_revision=asked.get(shift_id, {}).get(volunteer_id),
                )
            )
        return sorted(result, key=lambda suggestion: suggestion.place_id)
