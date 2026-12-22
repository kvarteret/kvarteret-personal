"""The volunteer's side: own shifts, free places to take or ask for, wishes, absence and the week
note."""

from __future__ import annotations

from datetime import date, datetime, timedelta

from app.observability import get_logger
from app.domain.qualifications.tables import PlaceKind, QualificationStatus
from app.domain.shifts.errors import (
    InvalidInputError,
    NotFoundError,
    NotPermittedError,
    OverlappingShiftError,
    PlaceTakenError,
    ShiftCancelledError,
    ShiftEndedError,
    ShiftStartedError,
    ShiftsError,
    WeekChangedError,
    WeekPublishedError,
)
from app.domain.shifts.facts import (
    Facts,
    VolunteerAccess,
    full_name,
    oslo_day,
    semester_of,
    span_of,
    trial_for,
)
from app.domain.shifts.models import (
    Actor,
    DeletedMessages,
    FreePlace,
    OwnPlacement,
    OwnTraining,
    TrainingPartner,
    TrainingRole,
    Placement,
    WishItem,
)
from app.domain.shifts.repository import Row
from app.domain.shifts.rules import (
    CONFIRMABLE,
    check_placement,
    week_bounds,
    week_start,
)
from app.domain.shifts.tables import WeekState, WishAnswer
from app.domain.shifts.service_base import ShiftsServiceBase, _week_of

logger = get_logger(__name__)


class VolunteerMixin(ShiftsServiceBase):
    async def list_free_places(
        self, volunteer_id: int, first: date, last: date | None, actor: Actor
    ) -> list[FreePlace]:
        """Free places in published weeks from ``first`` to ``last`` (no end when ``None``): in
        the volunteer's own bars, which they take or ask for, and in other bars of their pool
        where they have a qualification, which they ask for. Each row says which (``action``)."""
        self._require_self(actor, volunteer_id)
        today = self._today()
        settings = await self.repository.enabled_settings()
        enabled = {row["group_id"] for row in settings}
        starts, _ = week_bounds(first)
        ends = week_bounds(last)[1] if last is not None else None
        now = self._clock()
        shift_rows = [
            s
            for s in await self.repository.shifts_between(enabled, starts, ends)
            if not s["cancelled"]
            and s["starts_at"] > now
            and first <= oslo_day(s["starts_at"])
            and (last is None or oslo_day(s["starts_at"]) <= last)
        ]
        # Shifts are made for a whole semester, but few weeks are published: leave the drafts out
        # before loading the facts.
        weeks = await self.repository.weeks_of({_week_of(s) for s in shift_rows})
        shift_rows = [
            s
            for s in shift_rows
            if (weeks.get(_week_of(s)) or {}).get("state") == WeekState.PUBLISHED
        ]
        if not shift_rows:
            return []
        access = await VolunteerAccess.load(self.repository, volunteer_id, today, shift_rows, settings)
        shift_rows = [
            s for s in shift_rows
            if s["group_id"] in access.askable[semester_of(oslo_day(s["starts_at"]))]
        ]
        facts = await Facts.load(
            self.repository, shift_rows, {volunteer_id}, today=today, access=access
        )
        asked = await self._requests(shift_rows, weeks)
        draft_shifts: dict[int, bool] = {}
        free = []
        for shift in shift_rows:
            other_bar = shift["group_id"] not in access.own[semester_of(oslo_day(shift["starts_at"]))]
            on_trial = bool(facts.trials.get(volunteer_id))
            may_ask = self._may_ask(facts, volunteer_id, shift) and (
                not on_trial or facts.trial(volunteer_id, shift) is not None
            )
            if other_bar and not may_ask:
                continue
            requested = volunteer_id in asked.get(shift["id"], set())
            # One row per place kind on the shift, with the first free place to take.
            for kind, place_ids in self._free_by_kind(facts, shift).items():
                check = check_placement(
                    facts.placement_facts(
                        place_id=place_ids[0], volunteer_id=volunteer_id, by_leader=False, now=now
                    )
                )
                await self._mark_unpublished(check.refusals, draft_shifts)
                free.append(
                    FreePlace(
                        place_ids[0],
                        kind,
                        shift["id"],
                        shift["group_id"],
                        shift["title"],
                        shift["venue"],
                        shift["starts_at"],
                        shift["ends_at"],
                        free=len(place_ids),
                        refusals=list(check.refusals),
                        action=self._free_place_action(check.refusals, other_bar, may_ask),
                        requested=requested,
                    )
                )
        return free

    @staticmethod
    def _free_by_kind(facts: Facts, shift: Row) -> dict[PlaceKind, list[int]]:
        held = {p["place_id"] for p in facts.placements if not p["absent"]}
        by_kind: dict[PlaceKind, list[int]] = {}
        for place_id, place in facts.places.items():
            if place["shift_id"] == shift["id"] and place_id not in held:
                by_kind.setdefault(PlaceKind(place["place_kind"]), []).append(place_id)
        return by_kind

    @staticmethod
    def _ask_refusal(refusals: list[ShiftsError]) -> ShiftsError | None:
        # Leaders can confirm missing qualifications and courses, and place someone on trial.
        return next(
            (r for r in refusals if not isinstance(r, (*CONFIRMABLE, NotPermittedError))), None
        )

    @classmethod
    def _free_place_action(cls, refusals: list[ShiftsError], other_bar: bool, may_ask: bool) -> str | None:
        if not refusals and not other_bar:
            return "take"
        # Asking is for what a leader decides: a qualification or course a leader may confirm,
        # someone on trial (placed by a leader), or another bar. Not for age or being busy.
        if may_ask and cls._ask_refusal(refusals) is None:
            return "request"
        return None

    async def list_placements(self, volunteer_id: int, actor: Actor) -> list[OwnPlacement]:
        self._require_self(actor, volunteer_id)
        now = self._clock()
        rows = await self.repository.volunteer_placements(
            {volunteer_id}, now - timedelta(days=1), now + timedelta(days=366)
        )
        # Only published weeks: a draft is the leaders' plan and may still change, so the
        # volunteer sees a shift once its week is published.
        states = await self.repository.week_states({_week_of(r) for r in rows})
        visible = [
            r
            for r in rows
            if (r["leaves_at"] or r["ends_at"]) > now
            and states.get(_week_of(r)) == WeekState.PUBLISHED
        ]
        training = await self._own_training(volunteer_id, visible)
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
                training=training.get(r["id"]),
            )
            for r in visible
        ]

    async def _own_training(self, volunteer_id: int, rows: list[Row]) -> dict[int, OwnTraining]:
        """Per placement: whom the volunteer trains on the shift, or who trains them, by the rule
        of the board's warnings (shift_warnings). Absent people neither train nor are trained."""
        present = [r for r in rows if not r["absent"]]
        if not present:
            return {}
        shift_rows = []
        for shift_id in sorted({r["shift_id"] for r in present}):
            shift = await self.repository.shift(shift_id)
            if shift is not None:
                shift_rows.append(shift)
        facts = await Facts.load(self.repository, shift_rows, {volunteer_id}, today=self._today())

        def name(vid: int) -> str:
            return full_name(facts.volunteers.get(vid, {}))

        result: dict[int, OwnTraining] = {}
        for own in present:
            shift = facts.shifts.get(own["shift_id"])
            if shift is None:
                continue
            on_shift = []
            for p in facts.placements:
                place = facts.places.get(p["place_id"])
                if p["absent"] or place is None or place["shift_id"] != shift["id"]:
                    continue
                kind = PlaceKind(place["place_kind"])
                status = facts.qualification(p["volunteer_id"], shift, kind)
                _, trains = facts.approved_and_trains(p["volunteer_id"], shift)
                on_shift.append((p["volunteer_id"], kind, status, trains))
            me = next((x for x in on_shift if x[0] == volunteer_id), None)
            if me is None:
                continue
            others = [x for x in on_shift if x[0] != volunteer_id]
            if me[2] is QualificationStatus.IN_TRAINING:
                trainers = tuple(
                    TrainingPartner(name(vid), kind)
                    for vid, kind, _, trains in others
                    if me[1] in trains
                )
                result[own["id"]] = OwnTraining(TrainingRole.TRAINEE, trainers)
                continue
            trainees = tuple(
                TrainingPartner(name(vid), kind)
                for vid, kind, status, _ in others
                if status is QualificationStatus.IN_TRAINING and kind in me[3]
            )
            if trainees:
                result[own["id"]] = OwnTraining(TrainingRole.TRAINER, trainees)
        return result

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
        facts = await Facts.load(self.repository, shift_rows, {volunteer_id}, today=self._today())
        now = self._clock()
        return [
            WishItem(
                s["id"], s["group_id"], s["title"], s["starts_at"], s["ends_at"],
                facts.wish(volunteer_id, s),
            )
            for s in shift_rows
            if facts.week_state(s) is WeekState.DRAFT
            # Someone on trial also answers for published weeks, so a leader can pick their day.
            or (facts.trial(volunteer_id, s) is not None and s["starts_at"] > now)
        ]

    async def report_absence(
        self,
        placement_id: int,
        actor: Actor,
        message: str | None = None,
        *,
        expected_version: int | None = None,
    ) -> Placement:
        return await self._set_absence(
            placement_id, actor, absent=True, message=message, expected_version=expected_version
        )

    async def withdraw_absence(
        self, placement_id: int, actor: Actor, *, expected_version: int | None = None
    ) -> Placement:
        return await self._set_absence(
            placement_id, actor, absent=False, message=None, expected_version=expected_version
        )

    async def _set_absence(
        self,
        placement_id: int,
        actor: Actor,
        *,
        absent: bool,
        message: str | None,
        expected_version: int | None,
    ) -> Placement:
        placement, shift = await self._placement_and_shift(placement_id, lock=True)
        if not await self._leads(actor, shift["group_id"]):
            self._require_self(actor, placement["volunteer_id"])
        if self._clock() >= shift["ends_at"]:
            raise ShiftEndedError()
        if placement["absent"] and not absent:
            await self._require_still_free(placement, shift, actor)
        version = await self._touch_week(
            shift,
            actor,
            # Reported by someone else than the volunteer: a leader's change to the week.
            by_leader=actor.volunteer_id != placement["volunteer_id"],
            expected_version=expected_version,
        )
        if absent:
            await self._close_request(placement["volunteer_id"], shift)
        await self.repository.update_placement(
            placement_id, absent=absent, absence_message=message.strip() if message else None
        )
        return (await self._result(placement_id, [], version)).placement

    async def _require_still_free(self, placement: Row, shift: Row, actor: Actor) -> None:
        """Refuses when someone has the place now, or the volunteer is on another shift at the
        same time. Nothing else is checked: they already had the place."""
        volunteer_id = placement["volunteer_id"]
        await self.repository.lock_volunteers({volunteer_id})
        facts = await self._facts(shift, volunteer_id)
        check = check_placement(
            facts.placement_facts(
                place_id=placement["place_id"],
                volunteer_id=volunteer_id,
                # Other shifts they are absent from don't count, as when a leader places them.
                by_leader=True,
                now=self._clock(),
                span=span_of(shift, placement),
                ignore={placement["id"]},
            ),
            override=True,
        )
        clashes = [
            r for r in check.refusals if isinstance(r, PlaceTakenError | OverlappingShiftError)
        ]
        if not clashes:
            return
        if actor.volunteer_id == volunteer_id:
            await self._mark_unpublished(clashes)
        raise clashes[0]

    async def _close_request(self, volunteer_id: int, shift: Row) -> None:
        """Someone who asked for the shift and then reports absence no longer asks for it."""
        weeks = await self.repository.weeks_of({_week_of(shift)})
        asked = await self._requests([shift], weeks)
        if volunteer_id in asked.get(shift["id"], set()):
            await self.repository.set_wish(volunteer_id, shift["id"], WishAnswer.CAN.value)

    # Wishes and weeks

    async def _require_ask(
        self, facts: Facts, volunteer_id: int, shift: Row, now: datetime
    ) -> None:
        # An Ask is for the shift. Any free kind a leader can approve is enough.
        refusal: ShiftsError | None = PlaceTakenError()
        for ids in self._free_by_kind(facts, shift).values():
            check = check_placement(
                facts.placement_facts(
                    place_id=ids[0], volunteer_id=volunteer_id, by_leader=False, now=now
                )
            )
            refusal = self._ask_refusal(check.refusals)
            if refusal is None:
                return
        await self._mark_unpublished([refusal])
        raise refusal

    async def _lock_wish_selection(
        self, volunteer_id: int, answers: list[tuple[int, WishAnswer]]
    ) -> tuple[dict[int, Row], set[int], set[int], VolunteerAccess]:
        """Resolve visibility for the whole batch before reporting any individual refusal."""
        ids = sorted({sid for sid, _ in answers})
        keys = {}
        for sid in ids:
            shift = await self.repository.shift(sid)
            if shift is not None:
                keys[sid] = _week_of(shift)
        before = await self.repository.weeks_of(set(keys.values()))

        # Lock all Shifts by ID, then Weeks by key, before set_wish takes any Wish lock.
        # Missing, moved and inaccessible Shifts must all give the same 404.
        shifts = {}
        for sid, key in keys.items():
            shift = await self.repository.shift(sid, lock=True)
            if shift is not None and _week_of(shift) == key:
                shifts[sid] = shift
        published = set()
        changed = None
        for key in sorted({keys[sid] for sid in shifts}):
            week = await self.repository.lock_week(*key)
            previous = before.get(key, {})
            state = previous.get("state", WeekState.DRAFT)
            if week["state"] != state or week["version"] != previous.get("version", 0):
                if changed is None:
                    changed = WeekChangedError(week["version"])
            # A visiting volunteer must have access on both sides of a publication change.
            if week["state"] == state == WeekState.PUBLISHED:
                published.add(key)

        published_ids = {sid for sid in shifts if keys[sid] in published}
        withdrawing = [sid for sid, answer in answers if sid in published_ids and answer == WishAnswer.CANNOT]
        wants = {
            row["shift_id"] for row in await self.repository.wishes({volunteer_id}, withdrawing)
            if row["answer"] == WishAnswer.WANT.value
        }
        # A saved want can be withdrawn after losing access. A second answer for
        # the same Shift must still pass the ordinary access check.
        withdrawals_only = wants - {sid for sid, answer in answers if answer != WishAnswer.CANNOT}
        access = await VolunteerAccess.load(
            self.repository, volunteer_id, self._today(), list(shifts.values()),
            await self.repository.enabled_settings(),
        )
        for sid in ids:
            if sid not in shifts:
                raise NotFoundError("Shift", sid)
            if sid in withdrawals_only:
                continue
            day = oslo_day(shifts[sid]["starts_at"])
            groups = access.askable if sid in published_ids else access.own
            if shifts[sid]["group_id"] not in groups[semester_of(day)]:
                raise NotFoundError("Shift", sid)

        # Never let a planning want turn into an Ask, or expose a hidden Week version.
        if changed is not None:
            raise changed
        return shifts, published_ids, wants, access

    async def set_wishes(
        self, volunteer_id: int, answers: list[tuple[int, WishAnswer]], actor: Actor
    ) -> None:
        """Draft weeks: want, can or cannot, for shifts in the volunteer's own bars. Published
        weeks: asking for a shift ("want", which a leader sees and decides on) or taking that
        back ("cannot"), in their own bars and other bars of their pool, where they have a
        qualification for a place on the shift. Someone on trial answers anything for shifts in
        their trial, and asks only in their own bar. Anyone can withdraw an existing want
        before the shift starts, even after losing access."""
        self._require_self(actor, volunteer_id)
        shifts, published, wants, access = await self._lock_wish_selection(volunteer_id, answers)
        now = self._clock()
        trial_shifts = {
            sid for sid in published if trial_for(access.trials, shifts[sid], access.tree) is not None
        }
        asking = [
            shifts[sid] for sid, answer in answers
            if sid in published and (WishAnswer(answer) is not WishAnswer.CANNOT or sid in trial_shifts)
        ]
        facts = None
        if asking:
            facts = await Facts.load(
                self.repository, asking, {volunteer_id}, today=access.today, access=access
            )
        pending = []
        # Validate the whole batch before writing, then write in stable lock order.
        for shift_id, answer in sorted(answers, key=lambda pair: pair[0]):
            shift = shifts[shift_id]
            answer = WishAnswer(answer)
            if shift_id not in published:
                if shift["cancelled"] and answer is not WishAnswer.CANNOT:
                    raise ShiftCancelledError()
            elif answer is WishAnswer.CANNOT and shift_id in wants:
                wants.remove(shift_id)
            elif answer is WishAnswer.CANNOT and shift_id not in trial_shifts:
                # Outside a Trial, cannot only withdraws a stored want after publication.
                continue
            else:
                assert facts is not None
                in_trial = shift_id in trial_shifts
                if not in_trial and (facts.trials.get(volunteer_id) or answer is WishAnswer.CAN):
                    raise WeekPublishedError()
                if not self._may_ask(facts, volunteer_id, shift):
                    raise NotPermittedError("No qualification for any place on the shift.")
                if shift["cancelled"]:
                    raise ShiftCancelledError()
                if answer is WishAnswer.WANT:
                    await self._require_ask(facts, volunteer_id, shift, now)
                    wants.add(shift_id)
                else:
                    wants.discard(shift_id)
            if now >= shift["starts_at"]:
                raise ShiftStartedError()
            pending.append((shift_id, answer))
        for shift_id, answer in pending:
            await self.repository.set_wish(volunteer_id, shift_id, answer.value)

    async def set_weekday_wish(
        self, volunteer_id: int, weekday: int, answer: WishAnswer, actor: Actor
    ) -> None:
        self._require_self(actor, volunteer_id)
        if not 0 <= weekday <= 6:
            raise InvalidInputError("weekday", "must be 0 (Monday) to 6 (Sunday)")
        semester = semester_of(self._today())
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

    async def delete_old_messages(self) -> DeletedMessages:
        """The daily job, so it has no actor. Clears the text of absence messages and week notes
        one week after their week ended, in every group. That someone was absent or had the week
        off stays. It takes everything older too, so a missed day is caught up by the next."""
        this_week = week_start(self._today())
        # The week that ended last is kept; the one before it ended a week ago or more.
        first_kept = this_week - timedelta(days=7)
        starts, _ = week_bounds(first_kept)
        deleted = DeletedMessages(
            absence_messages=await self.repository.clear_absence_messages(starts),
            week_notes=await self.repository.clear_week_notes(first_kept),
        )
        logger.info(
            "shifts.old_messages.deleted",
            extra={"absences_cleared": deleted.absence_messages, "notes_cleared": deleted.week_notes},
            after_commit=True,
        )
        return deleted
