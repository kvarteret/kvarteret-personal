from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime


@dataclass(slots=True)
class CourseListItem:
    course_id: int
    name: str
    description: str | None
    created_at: datetime | None


@dataclass(slots=True)
class RequiredGroupItem:
    group_id: int
    group_name: str
    source: str | None = None
    editable: bool = False
    local: bool = False
    affected: list[str] = field(default_factory=list)
    has_parent: bool = False


@dataclass(slots=True)
class CourseCompletionItem:
    completion_id: int
    volunteer_id: int
    volunteer_name: str
    completed_semester_code: int
    completed_semester_label: str


@dataclass(slots=True)
class CourseAlternative:
    course_id: int
    name: str
    active: bool
    groups: list[str]


@dataclass(slots=True)
class CourseDetail:
    course_id: int
    name: str
    description: str | None
    created_at: datetime | None
    required_groups: list[RequiredGroupItem]
    recent_completions: list[CourseCompletionItem]
    delete_blockers: list[str]
    active: bool = True
    exceptions: list[RequiredGroupItem] = field(default_factory=list)
    available: list[RequiredGroupItem] = field(default_factory=list)
    equivalents: list[CourseAlternative] = field(default_factory=list)
    candidates: list[CourseAlternative] = field(default_factory=list)


@dataclass(slots=True)
class CourseSummary:
    course_id: int
    name: str
    description: str | None
    active: bool
    people: int
    latest: str | None
    groups: list[str]
    equivalents: list[str]


@dataclass(slots=True)
class CourseOverview:
    courses: list[CourseSummary]
    groups: dict[int, str]
    members: int | None
