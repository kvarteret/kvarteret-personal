from __future__ import annotations

import sys
from datetime import date
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts" / "shifts"))

from copy_verv_to_qualifications import (  # noqa: E402
    CONFIRM_ENV,
    CopyRefused,
    Verv,
    check_apply,
    counted_semesters,
    format_report,
    main,
    plan_copy,
)

from app.domain.qualifications.tables import PlaceKind  # noqa: E402

SPRING, AUTUMN = 20271, 20262
SEMESTERS = (SPRING, AUTUMN)
SK, SL, KOKK = PlaceKind.SKJENKER, PlaceKind.SKIFTLEDER, PlaceKind.KOKK
URL = "postgresql+asyncpg://postgres:secret@db.example.com:5432/personal"


def test_verv_give_place_kinds_once_per_person() -> None:
    verv = [
        Verv(1, "Barista", SPRING),
        Verv(1, "barista ", AUTUMN),  # another semester, other spelling
        Verv(2, "Skiftleder", SPRING),
        Verv(2, "Pubdyr", SPRING),
        Verv(3, "Kokk", SPRING),
    ]

    plan = plan_copy(verv, existing=set(), semesters=SEMESTERS)

    assert plan.to_add == [(1, SK), (2, SL), (2, SK), (3, KOKK)]
    assert plan.by_verv == {"Barista": 1, "Skiftleder": 1, "Pubdyr": 1, "Kokk": 1}


def test_pensjonist_and_hjelpsom_give_what_their_subgroup_does() -> None:
    bar, kitchen = 2, 4
    verv = [
        Verv(1, "Pensjonist", SPRING, bar),
        Verv(2, "Pensjonist", SPRING, kitchen),
        Verv(3, "Hjelpsom", SPRING, bar),
        Verv(4, "Hjelpsom", SPRING, kitchen),
    ]

    plan = plan_copy(verv, set(), semesters=SEMESTERS, kitchen_groups=frozenset({kitchen}))

    assert plan.to_add == [(1, SK), (2, KOKK), (3, SK), (4, KOKK)]
    assert plan.by_verv == {
        "Pensjonist": 1,
        "Pensjonist (kitchen)": 1,
        "Hjelpsom": 1,
        "Hjelpsom (kitchen)": 1,
    }


def test_pensjonist_and_hjelpsom_in_a_group_with_both_bar_and_kitchen_are_left_to_a_person() -> None:
    skjenke = 1
    verv = [
        Verv(1, "Kokk", SPRING, skjenke),
        Verv(2, "Skjenker", SPRING, skjenke),
        Verv(3, "Pensjonist", SPRING, skjenke),
        Verv(3, "Pensjonist", AUTUMN, skjenke),
        Verv(4, "Hjelpsom", SPRING, skjenke),
        # Also a barista, which says what they did.
        Verv(5, "Hjelpsom", SPRING, skjenke),
        Verv(5, "Barista", SPRING, 2),
    ]

    plan = plan_copy(verv, set(), semesters=SEMESTERS, mixed_groups=frozenset({skjenke}))

    assert plan.to_add == [(1, KOKK), (2, SK), (5, SK)]
    assert plan.undecided == {"Pensjonist": 1, "Hjelpsom": 2}
    assert plan.by_verv == {"Kokk": 1, "Skjenker": 1, "Barista": 1}


@pytest.mark.parametrize(
    ("today", "semesters"),
    [
        (date(2027, 1, 1), (20271, 20262)),
        (date(2027, 1, 11), (20271, 20262)),
        (date(2027, 8, 16), (20272, 20271)),
        (date(2026, 12, 31), (20262, 20261)),
    ],
)
def test_the_run_counts_its_own_semester_and_the_one_before(today, semesters) -> None:
    assert counted_semesters(today) == semesters


def test_older_verv_give_nothing_and_are_only_counted() -> None:
    verv = [
        Verv(1, "Barista", 20271),
        Verv(2, "Barista", 20262),
        Verv(3, "Barista", 20261),
        Verv(4, "Barista", 20261),
        Verv(4, "Kokk", 20262),
    ]

    plan = plan_copy(verv, set(), semesters=counted_semesters(date(2027, 1, 11)))

    assert plan.to_add == [(1, SK), (2, SK), (4, KOKK)]
    assert plan.only_older == 1


def test_unknown_verv_and_board_verv_give_nothing_and_are_reported() -> None:
    verv = [Verv(1, "Økonomiansvarlig", SPRING), Verv(2, None, SPRING), Verv(3, "Barista", SPRING)]

    plan = plan_copy(verv, set(), semesters=SEMESTERS)

    assert plan.to_add == [(3, SK)]
    assert plan.unrecognised == {"Økonomiansvarlig": 1, "(no verv)": 1}


def test_existing_qualifications_are_left_as_they_are() -> None:
    plan = plan_copy([Verv(1, "Skiftleder", SPRING)], existing={(1, SL)}, semesters=SEMESTERS)

    assert plan.to_add == [(1, SK)]
    assert plan.already == 1


def test_writing_needs_the_whole_target_confirmed() -> None:
    with pytest.raises(CopyRefused) as refused:
        check_apply(URL, None)
    assert "secret" not in str(refused.value)
    with pytest.raises(CopyRefused):
        check_apply(URL, "db.example.com")
    check_apply(URL, "postgres@db.example.com:5432/personal")


def test_the_report_has_counts_and_no_ids_or_names() -> None:
    verv = [
        Verv(4711, "Barista", SPRING),
        Verv(4712, "Leder", SPRING),
        Verv(4713, "Pensjonist", SPRING, 1),
        Verv(4714, "Barista", 20252),
    ]
    plan = plan_copy(verv, set(), semesters=SEMESTERS, mixed_groups=frozenset({1}))

    report = format_report(
        plan, "Skjenkegruppen", "postgres@db:5432/personal", applied=False, semesters=SEMESTERS
    )

    assert "471" not in report
    assert "Semesters counted: 2027 Vår, 2026 Høst" in report
    assert "both bar and kitchen verv):\n  Pensjonist: 1" in report
    assert "only older verv, who get nothing (some may need it by hand): 1" in report
    assert "Barista: 1" in report
    assert "Leder: 1" in report
    assert "Dry run" in report


def test_apply_without_confirmation_is_refused_before_connecting(capsys) -> None:
    assert main(["--apply"], env={"DATABASE_URL": URL}) == 1
    assert CONFIRM_ENV in capsys.readouterr().err
