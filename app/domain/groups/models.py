from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime


@dataclass(slots=True)
class GroupListItem:
    group_id: int
    name: str
    description: str | None
    active: bool
    active_until_semester: int
    parent_group_id: int | None
    discount_step: int | None


@dataclass(slots=True)
class GroupPositionItem:
    role_id: int
    role_name: str | None
    pingvin_points: int
    assignment_count: int
    delete_blockers: list[str]


@dataclass(slots=True)
class GroupMemberItem:
    history_id: int
    volunteer_id: int
    volunteer_name: str
    photo_url: str | None
    role_name: str | None
    semester_code: int
    semester_label: str
    contract_signed: bool
    role_id: int | None = None


@dataclass(slots=True)
class SemesterGroup:
    semester_code: int
    semester_label: str
    # None when the semester's members load on demand (history overview).
    members: list[GroupMemberItem] | None
    member_count: int = 0


@dataclass(slots=True)
class SemesterStats:
    semester_code: int
    semester_label: str
    member_count: int


@dataclass(slots=True)
class GroupMemberCount:
    group_id: int
    group_name: str
    member_count: int


@dataclass(slots=True)
class GroupBreakdownItem:
    group_name: str
    member_count: int


@dataclass(slots=True)
class OrgSemesterDetailed:
    semester_code: int
    semester_label: str
    unique_members: int
    groups: list[GroupBreakdownItem]


@dataclass(slots=True)
class SemesterRetentionStats:
    semester_code: int
    semester_label: str
    total_members: int
    retained_from_prev: int
    new_members: int
    retained_to_next_same_group: int
    retained_to_next_other_group: int
    retained_to_next: int
    churned: int


@dataclass(slots=True)
class SubgroupMembers:
    group_id: int
    name: str
    members: list[GroupMemberItem]
    role_names: dict[int, str | None] = field(default_factory=dict)


@dataclass(slots=True)
class GroupDetail:
    group_id: int
    name: str
    description: str | None
    active: bool
    active_until_semester: int
    active_until_label: str | None
    parent_group_id: int | None
    discount_step: int | None
    created_at: datetime | None
    recruitment_contact_email: str | None
    positions: list[GroupPositionItem]
    recent_members: list[GroupMemberItem]
    delete_blockers: list[str]
    recruitment_contact_volunteer_id: int | None = None
    recruitment_contact_volunteer_name: str | None = None
    # The groups under this one, each with this semester's members.
    subgroups: list[SubgroupMembers] = field(default_factory=list)
    archived_positions: list[GroupPositionItem] = field(default_factory=list)

    @property
    def current_member_count(self) -> int:
        ids = {m.volunteer_id for m in self.recent_members}
        ids.update(m.volunteer_id for child in self.subgroups for m in child.members)
        return len(ids)


def directory_tree(items: list[GroupListItem]) -> list[tuple]:
    """Keep filtered orphans and malformed cycles reachable without duplicating links."""
    active = {g.group_id: g for g in items if g.active}
    children = defaultdict(list)
    for g in active.values():
        children[g.parent_group_id].append(g)
    seen = set()

    def visit(g):
        seen.add(g.group_id)
        return g, [visit(c) for c in children[g.group_id] if c.group_id not in seen]

    roots = [visit(g) for g in active.values() if g.parent_group_id not in active]
    roots.extend(visit(g) for g in active.values() if g.group_id not in seen)
    return roots
