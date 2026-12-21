"""Read-only semester directory. Positions never grant access or create assignments."""

from dataclasses import dataclass, field

from app.config import BoardConfig
from app.domain.groups.queries import GroupDetail, GroupMemberItem
from app.shared.semester import get_current_semester_code


@dataclass
class Person:
    volunteer_id: int
    name: str
    assignments: list[GroupMemberItem] = field(default_factory=list)
    responsibilities: set[str] = field(default_factory=set)
    sources: list[str] = field(default_factory=list)
    priority: int | None = None
    representative: bool = False
    board_member: bool = False

    def add(self, member, priority, source, responsibilities):
        self.assignments.append(member)
        self.responsibilities.update(responsibilities)
        if source not in self.sources:
            self.sources.append(source)
        if priority is not None and (self.priority is None or priority < self.priority):
            self.priority = priority


@dataclass
class Section:
    group_id: int
    name: str
    people: dict[int, Person] = field(default_factory=dict)

    def person(self, member: GroupMemberItem) -> Person:
        return self.people.setdefault(
            member.volunteer_id, Person(member.volunteer_id, member.volunteer_name)
        )

    @property
    def ordered(self):
        return sorted(
            self.people.values(),
            key=lambda p: (
                p.priority is None,
                p.priority,
                p.name.casefold(),
                p.volunteer_id,
            ),
        )


@dataclass(frozen=True)
class AssignmentContext:
    group_id: int
    name: str
    responsibilities: list[str]
    board_member: bool


@dataclass
class Directory:
    board: Section | None
    board_name: str
    sections: list[Section]
    vacancies: list[tuple[str, int]]
    filled_positions: int
    local_sections: list[Section]
    context: dict[int, AssignmentContext]


def member_directory(
    group: GroupDetail, config: BoardConfig | None
) -> Directory | None:
    if not config or not group.active or config.semester != get_current_semester_code():
        return None
    root = group.group_id == config.group_id
    if not root and (
        group.parent_group_id != config.group_id or group.group_id not in config.groups
    ):
        return None
    board = Section(group.group_id, config.name) if root else None
    rules = {(r.group_id, r.role_id): r for r in config.roles}
    holders: dict[int, set[int]] = {}
    context = {}
    sections = []
    local_sections = []
    sources = [(group.group_id, group.name, group.recent_members)]
    sources.extend((s.group_id, s.name, s.members) for s in group.subgroups)
    for gid, name, members in sources:
        section = Section(gid, name)
        local = Section(gid, name) if root and gid == group.group_id else section
        local_sections.append(local)
        for member in members:
            rule = rules.get((gid, member.role_id))
            tags = rule.responsibilities if rule else []
            seat = rule is not None and rule.board_order is not None
            context[member.history_id] = AssignmentContext(
                gid, name, tags, bool(seat and not rule.alternate)
            )
            if local is not section:
                local.person(member).add(member, rule.priority if rule else None, name, tags)
            if seat and board:
                holder = board.person(member)
                holder.add(member, rule.board_order, name, tags)
                if not rule.alternate:
                    holder.board_member = True
                holders.setdefault(rule.role_id, set()).add(member.volunteer_id)
                if gid == group.group_id:
                    continue
            person = section.person(member)
            person.add(member, rule.priority if rule else None, name, tags)
            if seat and not rule.alternate:
                person.representative = True
                person.board_member = True
        if section.people or gid != group.group_id:
            sections.append(section)
    vacancies = []
    if board:
        positions = {(group.group_id, p.role_id): p.role_name for p in group.positions}
        for child in group.subgroups:
            for role_id, title in child.role_names.items():
                positions[child.group_id, role_id] = f"{child.name} · {title or role_id}"
        for key, rule in rules.items():
            if rule.board_order and rule.expected and key in positions:
                missing = rule.expected - len(holders.get(rule.role_id, set()))
                if missing > 0:
                    vacancies.append((positions[key] or "", missing))
    filled = sum(len(ids) for ids in holders.values())
    return Directory(board, config.name, sections, vacancies, filled, local_sections, context)
