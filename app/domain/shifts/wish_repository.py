"""Wish and Ask persistence in the caller's request transaction."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import and_, case, func, or_, select
from sqlalchemy.dialects.postgresql import insert

from app.db.repository import SqlAlchemyRepository
from app.domain.shifts.tables import shift_weekday_wishes, shift_wishes, shifts

Row = dict[str, Any]


class WishRepository(SqlAlchemyRepository):
    async def wishes(self, volunteer_ids: set[int], shift_ids: list[int]) -> list[Row]:
        if not volunteer_ids or not shift_ids:
            return []
        return await self.fetch_all_mappings(
            select(shift_wishes).where(
                shift_wishes.c.volunteer_id.in_(volunteer_ids),
                shift_wishes.c.shift_id.in_(shift_ids),
            )
        )

    async def requests(self, shifts_since: list[tuple[list[int], datetime]]) -> list[Row]:
        """Who answered "want" for the shifts of each pair after its time: asking for the shift
        once the week is published."""
        if not shifts_since:
            return []
        w = shift_wishes
        conditions = [
            and_(w.c.shift_id.in_(shift_ids), w.c.updated_at >= since)
            for shift_ids, since in shifts_since
        ]
        return await self.fetch_all_mappings(
            select(w.c.shift_id, w.c.volunteer_id, w.c.updated_at).where(w.c.answer == "want", or_(*conditions))
        )

    async def weekday_wishes(self, volunteer_ids: set[int], semesters: set[int]) -> list[Row]:
        if not volunteer_ids:
            return []
        return await self.fetch_all_mappings(
            select(shift_weekday_wishes).where(
                shift_weekday_wishes.c.volunteer_id.in_(volunteer_ids),
                shift_weekday_wishes.c.semester.in_(semesters),
            )
        )

    async def lock_wishes(self, volunteer_id: int) -> None:
        # Also covers missing rows and writes from older clients.
        await self.execute(
            select(func.pg_advisory_xact_lock(func.hashtextextended(f"wishes:{volunteer_id}", 0)))
        )

    async def lock_wish_shifts(self, ids: list[int]) -> list[Row]:
        return await self.fetch_all_mappings(
            select(shifts)
            .where(shifts.c.id.in_(ids))
            .order_by(shifts.c.id)
            .with_for_update(key_share=True)
        )

    async def set_wish(
        self, volunteer_id: int, shift_id: int, answer: str, *, published: bool = False,
        prior: str | None = None,
    ) -> None:
        await self.lock_wishes(volunteer_id)
        await self.write_locked_wishes(
            volunteer_id, [(shift_id, answer, False)], published=published, prior=prior
        )

    async def write_locked_wishes(
        self, volunteer_id: int, answers: list[tuple[int, str | None, bool]], *,
        published: bool = False, prior: str | None = None,
    ) -> None:
        """Caller holds lock_wishes. Real time distinguishes Wishes from post-publication Asks."""
        stmt = insert(shift_wishes).values([
            {
                "volunteer_id": volunteer_id,
                "shift_id": sid,
                "answer": answer,
                "inherit": inherit,
                # A weekday default may be the only prior answer.
                "planning_answer": prior if published else None,
                "ask_withdrawn": published and answer == "cannot",
                "planning_captured": published,
                "updated_at": func.clock_timestamp(),
            }
            for sid, answer, inherit in answers
        ])
        await self.execute(stmt.on_conflict_do_update(
            index_elements=[shift_wishes.c.shift_id, shift_wishes.c.volunteer_id],
            set_={
                "planning_captured": published,
                "planning_answer": case(
                    (shift_wishes.c.planning_captured, shift_wishes.c.planning_answer),
                    (shift_wishes.c.inherit, stmt.excluded.planning_answer),
                    else_=shift_wishes.c.answer,
                ) if published else None,
                # A self-take writes CAN. It must not undo an earlier withdrawal.
                "ask_withdrawn": case(
                    (stmt.excluded.answer == "can", shift_wishes.c.ask_withdrawn),
                    else_=stmt.excluded.ask_withdrawn,
                ) if published else False,
                "answer": stmt.excluded.answer,
                "inherit": stmt.excluded.inherit,
                # Distinguish successive writes even at the same clock tick.
                "updated_at": func.greatest(
                    stmt.excluded.updated_at, shift_wishes.c.updated_at + timedelta(microseconds=1)
                ),
            },
        ))

    async def set_weekday_wish(
        self, volunteer_id: int, semester: int, weekday: int, answer: str
    ) -> None:
        await self.lock_wishes(volunteer_id)
        t = shift_weekday_wishes
        await self.execute(
            insert(t)
            .values(volunteer_id=volunteer_id, semester=semester, weekday=weekday, answer=answer)
            .on_conflict_do_update(
                index_elements=[t.c.volunteer_id, t.c.semester, t.c.weekday],
                set_={"answer": answer, "updated_at": func.now()},
            )
        )
