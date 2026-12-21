from sqlalchemy import select
from app.db.repository import SqlAlchemyRepository
from app.domain.groups.models import GroupMemberItem, SubgroupMembers
from app.domain.groups.tables import groups
from app.domain.role_assignments.tables import assignment_roles, role_assignments
from app.domain.volunteers.tables import volunteer_photos, volunteer_records
from app.media_tokens import build_photo_media_url
from app.shared.semester import format_semester_code
from app.shared.text import build_full_name


class SubgroupQueries(SqlAlchemyRepository):
    async def _get_subgroup_members(
        self, group_id: int, semester: int
    ) -> list[SubgroupMembers]:
        """The active groups under this one, at every level, each with the semester's members: a
        verv in a subgroup also makes one a member of the group above."""
        tree = (
            select(groups.c.id, groups.c.name)
            .where(groups.c.parent_group_id == group_id, groups.c.is_active.is_(True))
            .cte("subgroups", recursive=True)
        )
        # UNION, not UNION ALL: a loop in the parents ends instead of running forever.
        tree = tree.union(
            select(groups.c.id, groups.c.name).where(
                groups.c.parent_group_id == tree.c.id, groups.c.is_active.is_(True)
            )
        )
        subgroup_rows = await self.fetch_all_mappings(
            select(
                tree.c.id, tree.c.name,
                assignment_roles.c.id.label("role_id"),
                assignment_roles.c.name.label("role_name"),
            )
            .select_from(
                tree.outerjoin(
                    assignment_roles,
                    (assignment_roles.c.group_id == tree.c.id) & assignment_roles.c.archived.is_(False),
                )
            )
            .where(tree.c.id != group_id)
            .order_by(tree.c.name.asc())
        )
        if not subgroup_rows:
            return []
        subgroups: dict[int, SubgroupMembers] = {}
        for row in subgroup_rows:
            gid = row["id"]
            if gid not in subgroups:
                subgroups[gid] = SubgroupMembers(gid, row["name"], [])
            if row.get("role_id") is not None:
                subgroups[gid].role_names[row["role_id"]] = row["role_name"]
        rows = await self.fetch_all_mappings(
            select(
                role_assignments.c.id,
                role_assignments.c.group_id,
                role_assignments.c.volunteer_id,
                role_assignments.c.semester,
                role_assignments.c.contract_signed,
                volunteer_records.c.first_name,
                volunteer_records.c.last_name,
                volunteer_photos.c.sha1,
                volunteer_photos.c.filetype,
                assignment_roles.c.id.label("member_role_id"),
                assignment_roles.c.name.label("role_name"),
            )
            .select_from(
                role_assignments.join(
                    volunteer_records,
                    volunteer_records.c.id == role_assignments.c.volunteer_id,
                )
                .outerjoin(
                    volunteer_photos,
                    volunteer_photos.c.volunteer_id == volunteer_records.c.id,
                )
                .outerjoin(
                    assignment_roles,
                    assignment_roles.c.id == role_assignments.c.role_id,
                )
            )
            .where(
                role_assignments.c.group_id.in_(list(subgroups)),
                role_assignments.c.semester == semester,
            )
            .order_by(
                volunteer_records.c.last_name.asc(),
                volunteer_records.c.first_name.asc(),
                role_assignments.c.id.asc(),
            )
        )
        for row in rows:
            subgroups[row["group_id"]].members.append(
                GroupMemberItem(
                    history_id=row["id"],
                    volunteer_id=row["volunteer_id"],
                    volunteer_name=build_full_name(
                        row.get("first_name"), row.get("last_name")
                    ),
                    photo_url=_build_group_member_photo_url(
                        row.get("sha1"), row.get("filetype")
                    ),
                    role_id=row.get("member_role_id"),
                    role_name=row.get("role_name"),
                    semester_code=row["semester"],
                    semester_label=format_semester_code(row["semester"])
                    or str(row["semester"]),
                    contract_signed=row["contract_signed"],
                )
            )
        return list(subgroups.values())


def _build_group_member_photo_url(sha1: str | None, filetype: str | None) -> str | None:
    if not sha1 or not filetype:
        return None
    return build_photo_media_url(f"{sha1}.{filetype}")
