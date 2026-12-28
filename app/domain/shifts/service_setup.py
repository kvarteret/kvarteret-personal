"""A group's setup: settings, templates, closed periods and generating shifts.
"""

from __future__ import annotations

from datetime import date

from app.domain.qualifications.tables import PlaceKind
from app.domain.shifts.errors import (
    InvalidInputError,
    NotFoundError,
    NotPermittedError,
)
from app.domain.shifts.facts import (
    descendants,
    oslo_day,
)
from app.domain.shifts.models import (
    Actor,
    ClosedPeriod,
    GenerateResult,
    GroupSettings,
    Template,
)
from app.domain.shifts.rules import (
    check_place_count,
    generation_dates,
    shift_times,
    week_bounds,
    week_start,
)
from app.domain.shifts.service_base import ShiftsServiceBase


def schedule_numbers(templates: list[dict]) -> dict[int, int]:
    """Reserve explicit slots first. Resolve automatic slots from the whole Bar schedule."""
    active = [t for t in templates if t["active"]]
    used: dict[int, set[int]] = {}
    result = {}
    for row in active:
        taken = used.setdefault(row["weekday"], set())
        number = row["number_override"]
        if number is not None:
            if number in taken or not 1 <= number <= 32767:
                raise InvalidInputError("shift_number", "must be positive and unique per weekday")
            taken.add(number)
            result[row["id"]] = number
    for row in sorted(active, key=lambda t: (t["start_time"], t["id"])):
        if row["id"] not in result:
            taken = used[row["weekday"]]
            number = 1
            while number in taken:
                number += 1
            taken.add(number)
            result[row["id"]] = number
    return result


class GroupSetupMixin(ShiftsServiceBase):
    # Setting up

    async def get_group_settings(self, group_id: int, actor: Actor) -> GroupSettings:
        await self._require_leader(actor, group_id)
        row = await self.repository.settings(group_id)
        if row is None:
            return GroupSettings(group_id, enabled=False, pool_group_id=None)
        return GroupSettings(
            group_id, row["enabled"], row["pool_group_id"], row["training_shifts_needed"]
        )

    async def save_group_settings(self, settings: GroupSettings, actor: Actor) -> GroupSettings:
        await self._require_leader(actor, settings.group_id)
        if settings.pool_group_id is not None:
            tree = await self._tree()
            if settings.group_id not in descendants(settings.pool_group_id, tree):
                raise InvalidInputError(
                    "pool_group_id", "must be the group itself or a group above it"
                )
            # Only someone who leads a group may use it as a pool. A pool already chosen stays
            # when the bar's own leader saves the other settings.
            current = await self.repository.settings(settings.group_id) or {}
            if settings.pool_group_id != current.get("pool_group_id") and not await self._leads(
                actor, settings.pool_group_id
            ):
                raise NotPermittedError(f"Not a leader of group {settings.pool_group_id}.")
        if not 1 <= settings.training_shifts_needed <= 20:
            raise InvalidInputError("training_shifts_needed", "must be 1 to 20")
        await self.repository.save_settings(
            settings.group_id,
            settings.enabled,
            settings.pool_group_id,
            settings.training_shifts_needed,
        )
        return settings

    async def list_templates(self, group_id: int, actor: Actor) -> list[Template]:
        await self._require_leader(actor, group_id)
        rows = await self.repository.templates(group_id)
        numbers = schedule_numbers(rows)
        places = await self.repository.template_places([r["id"] for r in rows])
        return [
            Template(
                template_id=r["id"],
                shift_number=numbers.get(r["id"]),
                number_override=r["number_override"],
                group_id=r["group_id"],
                venue_id=r["venue_id"],
                title=r["title"],
                weekday=r["weekday"],
                start_time=r["start_time"],
                end_time=r["end_time"],
                active=r["active"],
                places=[PlaceKind(p["place_kind"]) for p in places if p["template_id"] == r["id"]],
            )
            for r in rows
        ]

    async def number_template(
        self, group_id: int, template_id: int, number: int | None, expected: int | None,
        expected_weekday: int, actor: Actor,
    ) -> list[Template]:
        await self._require_leader(actor, group_id)
        await self.repository.lock_schedule(group_id)
        rows = await self.repository.templates(group_id)
        row = next((r for r in rows if r["id"] == template_id and r["active"]), None)
        if row is None:
            raise NotFoundError("Template", template_id)
        if row["weekday"] != expected_weekday or row["number_override"] != expected:
            raise InvalidInputError("expected", "refresh the weekly schedule")
        schedule_numbers([
            {**r, "number_override": number} if r is row else r for r in rows
        ])
        await self.repository.set_number(template_id, number)
        return await self.list_templates(group_id, actor)

    async def save_template(self, template: Template, actor: Actor) -> Template:
        await self._require_leader(actor, template.group_id)
        await self.repository.lock_schedule(template.group_id)
        if template.template_id is not None:
            if await self.repository.template_group(template.template_id) != template.group_id:
                raise NotFoundError("Template", template.template_id)
        if not template.title.strip():
            raise InvalidInputError("title", "must not be empty")
        if not 0 <= template.weekday <= 6:
            raise InvalidInputError("weekday", "must be 0 (Monday) to 6 (Sunday)")
        if template.start_time == template.end_time:
            raise InvalidInputError("end_time", "must differ from the start time")
        if not await self.repository.venue_exists(template.venue_id):
            raise InvalidInputError("venue_id", "unknown venue")
        check_place_count(len(template.places))
        template_id = await self.repository.save_template(
            template.template_id,
            {
                "group_id": template.group_id,
                "venue_id": template.venue_id,
                "title": template.title.strip(),
                "weekday": template.weekday,
                "start_time": template.start_time,
                "end_time": template.end_time,
                "active": template.active,
            },
            [PlaceKind(kind).value for kind in template.places],
        )
        # Validate overrides again when a template changes weekday or becomes active.
        saved = await self.list_templates(template.group_id, actor)
        return next(t for t in saved if t.template_id == template_id)

    async def list_closed_periods(self, group_id: int, actor: Actor) -> list[ClosedPeriod]:
        await self._require_leader(actor, group_id)
        return [
            ClosedPeriod(r["id"], r["group_id"], r["starts_on"], r["ends_on"], r["label"])
            for r in await self.repository.closed_periods(group_id)
        ]

    async def add_closed_period(
        self, group_id: int, starts_on: date, ends_on: date, label: str, actor: Actor
    ) -> ClosedPeriod:
        await self._require_leader(actor, group_id)
        if ends_on < starts_on:
            raise InvalidInputError("ends_on", "must not be before the start")
        if not label.strip():
            raise InvalidInputError("label", "must not be empty")
        await self.repository.lock_schedule(group_id)
        period_id = await self.repository.add_closed_period(
            group_id, starts_on, ends_on, label.strip()
        )
        return ClosedPeriod(period_id, group_id, starts_on, ends_on, label.strip())

    async def remove_closed_period(self, group_id: int, period_id: int, actor: Actor) -> None:
        await self._require_leader(actor, group_id)
        await self.repository.lock_schedule(group_id)
        if not await self.repository.remove_closed_period(period_id, group_id):
            raise NotFoundError("Closed period", period_id)

    async def generate_shifts(
        self, group_id: int, first: date, last: date, actor: Actor, *, dry_run: bool = False
    ) -> GenerateResult:
        await self._require_leader(actor, group_id)
        if last < first:
            raise InvalidInputError("last", "must not be before the first date")
        if (last - first).days > 200:
            raise InvalidInputError("last", "at most 200 days at a time")
        await self.repository.lock_schedule(group_id)
        closed = [(p.starts_on, p.ends_on) for p in await self.list_closed_periods(group_id, actor)]
        templates = await self.repository.templates(group_id, active_only=True)
        numbers = schedule_numbers(templates)
        places = await self.repository.template_places([t["id"] for t in templates])
        range_starts, _ = week_bounds(week_start(first))
        _, range_ends = week_bounds(week_start(last))
        shifts = await self.repository.shifts_between({group_id}, range_starts, range_ends)
        existing = {(s["template_id"], oslo_day(s["starts_at"])) for s in shifts}
        # Cancelled shifts retain their number even when hidden from Wishes.
        occupied = {(s["shift_number"], oslo_day(s["starts_at"])) for s in shifts}
        # Check the whole range before writing any part of an overlapping schedule.
        open_dates = {
            weekday: set(generation_dates(weekday, first, last, closed))
            for weekday in {t["weekday"] for t in templates}
        }
        for template in templates:
            template_id = template["id"]
            for day in sorted(open_dates[template["weekday"]]):
                if (template_id, day) not in existing and (numbers[template_id], day) in occupied:
                    raise InvalidInputError("shift_number", f"already reserved on {day}")

        result = GenerateResult(created=[], skipped=[], blocked=[])
        for template in templates:
            kinds = [p["place_kind"] for p in places if p["template_id"] == template["id"]]
            open_days = open_dates[template["weekday"]]
            for day in generation_dates(template["weekday"], first, last, []):
                key = (template["id"], day)
                if day not in open_days:
                    result.blocked.append(key)
                elif key in existing:
                    result.skipped.append(key)
                elif dry_run:
                    result.created.append(key)
                else:
                    starts_at, ends_at = shift_times(
                        day, template["start_time"], template["end_time"]
                    )
                    shift_id = await self.repository.insert_shift(
                        group_id=group_id,
                        template_id=template["id"],
                        shift_number=numbers[template["id"]],
                        venue_id=template["venue_id"],
                        title=template["title"],
                        starts_at=starts_at,
                        ends_at=ends_at,
                        place_kinds=kinds,
                    )
                    (result.created if shift_id is not None else result.skipped).append(key)
        return result
