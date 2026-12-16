"""The volunteer's side: own shifts, free places to take or ask for, wishes, absence and the week
note."""

from __future__ import annotations

from datetime import date, timedelta

from app.observability import get_logger
from app.domain.qualifications.tables import PlaceKind, QualificationStatus
from app.domain.shifts.errors import (
    InvalidInputError,
    NotFoundError,
    NotPermittedError,
    OverlappingShiftError,
    PlaceTakenError,
    ShiftEndedError,
    ShiftStartedError,
    ShiftsError,
    WeekPublishedError,
)
from app.domain.shifts.facts import (
    Facts,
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
        enabled = {row["group_id"] for row in await self.repository.enabled_settings()}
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
        # Which bars are theirs depends on the verv that count on the shift's day, not today's.
        own: dict[int, set[int]] = {}
        askable: dict[int, set[int]] = {}
        for s in shift_rows:
            day = oslo_day(s["starts_at"])
            if semester_of(day) not in own:
                own[semester_of(day)] = await self._own_groups(volunteer_id, day)
                askable[semester_of(day)] = await self._request_groups(volunteer_id, day)
        shift_rows = [
            s for s in shift_rows if s["group_id"] in askable[semester_of(oslo_day(s["starts_at"]))]
        ]
        facts = await Facts.load(self.repository, shift_rows, {volunteer_id}, today=today)
        asked = await self._requests(shift_rows, weeks)
        draft_shifts: dict[int, bool] = {}
        free = []
        for shift in shift_rows:
            other_bar = shift["group_id"] not in own[semester_of(oslo_day(shift["starts_at"]))]
            on_trial = bool(facts.trials.get(volunteer_id))
            may_ask = self._may_ask(facts, volunteer_id, shift) and (
                not on_trial or facts.trial(volunteer_id, shift) is not None
            )
            if other_bar and not may_ask:
                continue
            requested = volunteer_id in asked.get(shift["id"], set())
            # One row per place kind on the shift, with the first free place to take.
            by_kind: dict[PlaceKind, list[int]] = {}
            for place_id, place in facts.places.items():
                held = any(
                    p["place_id"] == place_id and not p["absent"] for p in facts.placements
                )
                if place["shift_id"] == shift["id"] and not held:
                    by_kind.setdefault(PlaceKind(place["place_kind"]), []).append(place_id)
            for kind, place_ids in by_kind.items():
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
    def _free_place_action(refusals: list[ShiftsError], other_bar: bool, may_ask: bool) -> str | None:
        if not refusals and not other_bar:
            return "take"
        # Asking is for what a leader decides: a qualification or course a leader may confirm,
        # someone on trial (placed by a leader), or another bar. Not for age or being busy.
        if may_ask and all(isinstance(r, (*CONFIRMABLE, NotPermittedError)) for r in refusals):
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

    async def set_wishes(
        self, volunteer_id: int, answers: list[tuple[int, WishAnswer]], actor: Actor
    ) -> None:
        """Draft weeks: want, can or cannot, for shifts in the volunteer's own bars. Published
        weeks: asking for a shift ("want", which a leader sees and decides on) or taking that
        back ("cannot"), in their own bars and other bars of their pool, where they have a
        qualification for a place on the shift. Someone on trial answers anything for shifts in
        their trial, and asks only in their own bar."""
        self._require_self(actor, volunteer_id)
        now = self._clock()
        trials = await self.repository.trials({volunteer_id})
        tree = await self._tree() if trials else {}
        # By id, so two saves at the same moment never wait for each other.
        for shift_id, answer in sorted(answers, key=lambda pair: pair[0]):
            shift = await self.repository.shift(shift_id)
            if shift is None:
                raise NotFoundError("Shift", shift_id)
            day = oslo_day(shift["starts_at"])
            state = await self.repository.week_state(shift["group_id"], week_start(day))
            if state == WeekState.PUBLISHED:
                if shift["group_id"] not in await self._request_groups(volunteer_id, day):
                    raise NotFoundError("Shift", shift_id)
                in_trial = trial_for(trials, shift, tree) is not None
                if trials and not in_trial:
                    raise WeekPublishedError()
                # Only asking (want) or taking it back (cannot); "can" is for draft weeks.
                if not in_trial and WishAnswer(answer) is WishAnswer.CAN:
                    raise WeekPublishedError()
                facts = await Facts.load(self.repository, [shift], {volunteer_id}, today=self._today())
                if not self._may_ask(facts, volunteer_id, shift):
                    raise NotPermittedError("No qualification for any place on the shift.")
            elif shift["group_id"] not in await self._own_groups(volunteer_id, day):
                raise NotFoundError("Shift", shift_id)
            if now >= shift["starts_at"]:
                raise ShiftStartedError()
            await self.repository.set_wish(volunteer_id, shift_id, WishAnswer(answer).value)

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
