"""Which semesters' verv count for a day."""

from __future__ import annotations

from datetime import date

from app.domain.shifts.facts import verv_semesters


def test_a_day_this_semester_counts_only_this_semester() -> None:
    assert verv_semesters(date(2026, 12, 20), date(2026, 12, 14)) == {20262}


def test_planning_the_next_semester_counts_this_one_too() -> None:
    assert verv_semesters(date(2027, 1, 15), date(2026, 12, 14)) == {20262, 20271}
    assert verv_semesters(date(2027, 8, 20), date(2027, 6, 10)) == {20271, 20272}


def test_this_semester_does_not_count_further_ahead_than_the_next() -> None:
    assert verv_semesters(date(2027, 9, 10), date(2026, 12, 14)) == {20272}
    assert verv_semesters(date(2028, 1, 14), date(2027, 6, 10)) == {20281}


def test_a_past_day_counts_only_its_own_semester() -> None:
    assert verv_semesters(date(2026, 12, 20), date(2027, 1, 4)) == {20262}


def test_without_today_only_the_day_counts() -> None:
    assert verv_semesters(date(2027, 1, 15), None) == {20271}
