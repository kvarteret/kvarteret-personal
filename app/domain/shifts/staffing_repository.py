"""Resolve the staffing policy's Group in the current request transaction."""

from sqlalchemy import select

from app.domain.groups.tables import groups
from app.domain.shifts.repository import ShiftsRepository


async def is_stjernesalen(repository: ShiftsRepository, group_id: int) -> bool:
    # Personal keeps the unique slug when a Group's display name changes.
    pilot_id = await repository.fetch_scalar(
        select(groups.c.id).where(groups.c.slug == "stjernesalen")
    )
    return group_id == pilot_id
