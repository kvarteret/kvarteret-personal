"""Ask decisions without PostgreSQL."""

from datetime import datetime, UTC
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest

from app.api.v1.shifts_responses import error_body
from app.domain.qualifications.tables import PlaceKind
from app.domain.shifts.errors import (
    AgeRequirementNotMetError,
    NotQualifiedError,
    OverlappingShiftError,
    PlaceTakenError,
)
from app.domain.shifts.facts import Facts, semester_of
from app.domain.shifts.models import Actor
from app.domain.shifts.repository import ShiftsRepository
from app.domain.shifts.service import ShiftsService
from app.domain.shifts.tables import WeekState, WishAnswer


def test_own_bar_take_and_visiting_ask() -> None:
    action = ShiftsService._free_place_action
    assert action([], other_bar=False, may_ask=True) == "take"
    assert action([], other_bar=True, may_ask=True) == "request"
    assert action([], other_bar=True, may_ask=False) is None


@pytest.mark.parametrize("hard", [AgeRequirementNotMetError(20), OverlappingShiftError(3)])
def test_leader_confirmation_cannot_hide_a_hard_refusal(hard) -> None:
    refusals = [NotQualifiedError("skiftleder")]
    assert ShiftsService._free_place_action(refusals, False, True) == "request"
    assert ShiftsService._free_place_action([*refusals, hard], False, True) is None
    assert ShiftsService._ask_refusal([*refusals, hard]) is hard


async def test_last_place_filled_after_listing_refuses_ask_without_writing(monkeypatch) -> None:
    repo = AsyncMock(spec=ShiftsRepository)
    service = ShiftsService(repo, clock=lambda: datetime(2027, 1, 1, tzinfo=UTC))
    shift = {"id": 2, "group_id": 1, "starts_at": datetime(2027, 1, 8, tzinfo=UTC), "cancelled": False}
    week = {"state": WeekState.PUBLISHED, "version": 1}
    repo.shift.return_value = shift
    repo.weeks_of.side_effect = lambda keys: dict.fromkeys(keys, week)
    repo.lock_week.return_value = week
    repo.group_tree.return_value = {1: (None, "Bar")}
    repo.enabled_settings.return_value = [{"group_id": 1, "pool_group_id": None}]
    repo.memberships.return_value = [{"group_id": 1, "semester": semester_of(shift["starts_at"].date())}]
    repo.trials.return_value = []
    facts = Mock(spec=Facts)
    facts.trials = {}
    facts.trial.return_value = None
    facts.places = {7: {"shift_id": 2, "place_kind": "skjenker"}}
    facts.placements = []
    monkeypatch.setattr(Facts, "load", AsyncMock(return_value=facts))
    assert service._free_by_kind(facts, shift) == {PlaceKind.SKJENKER: [7]}

    facts.placements.append({"place_id": 7, "absent": False})
    with pytest.raises(PlaceTakenError) as refused:
        await service.set_wishes(10, [(2, WishAnswer.WANT)], Actor(uuid4(), volunteer_id=10))
    assert error_body(refused.value).code == "place_taken"
    repo.set_wish.assert_not_awaited()
