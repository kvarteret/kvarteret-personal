"""Draft-only writes through real mobile sessions and PostgreSQL."""

import asyncio
from contextlib import asynccontextmanager
from datetime import date, timedelta

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.session import reset_request_session, set_request_session
from app.domain.shifts.models import Actor
from app.domain.shifts.errors import (
    NotFoundError,
    NotPermittedError,
    ShiftCancelledError,
    ShiftStartedError,
)
from tests.e2e.conftest import requires_e2e_database
from tests.e2e.test_shifts_service import ADMIN, KARI, OLA, STJERNESALEN, WEEK
from tests.e2e import test_volunteer_shifts_api as mobile

http_client = mobile.client
seeded = mobile.places
other_client = mobile.client
BASE = mobile.BASE
_service = mobile._service

pytestmark = requires_e2e_database
URL = f"{BASE}/wishes"


@asynccontextmanager
async def leader(engine):
    async with AsyncSession(engine) as session, session.begin():
        token = set_request_session(session)
        try:
            yield _service()
        finally:
            reset_request_session(token)


async def read(http):
    result = await http.get(URL, params={"month": "2027-01"})
    return {r["shift_id"]: r["answer"] for r in result.json()}


@pytest_asyncio.fixture
async def drafts(seeded, e2e_engine, http_client):
    async with leader(e2e_engine) as service:
        await service.generate_shifts(STJERNESALEN, WEEK, date(2027, 1, 31), ADMIN)
    ids = list(await read(http_client))
    assert len(ids) == 2
    return ids


async def snapshot(http, ids):
    result = await http.post(f"{URL}/snapshot", json={"shift_ids": ids})
    assert result.status_code == 200, result.text
    return result.json()


async def write(http, states, status=200):
    result = await http.put(f"{URL}/draft", json={"answers": states})
    assert result.status_code == status, result.text
    return result.json()


def answer(state, value):
    return dict(state, answer=value, inherit=False)


async def test_clear_masks_default_and_undo_restores_mixed_values(
    drafts, http_client, other_client
):
    a, b = drafts
    assert (
        await http_client.put(f"{BASE}/weekday-wishes/4", json={"answer": "can"})
    ).status_code == 204
    initial = await snapshot(http_client, drafts)
    assert [x["answer"] for x in initial] == ["can", "can"]
    await write(http_client, [answer(initial[0], None)])
    assert await read(other_client) == {a: None, b: "can"}
    before = await snapshot(http_client, drafts)
    saved = await write(http_client, [answer(s, "want") for s in before])
    assert await read(http_client) == {a: "want", b: "want"}
    undo = [
        dict(old, revision=new["revision"])
        for old, new in zip(before, saved, strict=True)
    ]
    await write(http_client, undo)
    assert await read(http_client) == {a: None, b: "can"}
    await http_client.put(f"{BASE}/weekday-wishes/4", json={"answer": "cannot"})
    assert await read(http_client) == {a: None, b: "cannot"}


async def test_lost_response_and_stale_undo_with_legacy_edit(drafts, http_client):
    a, b = drafts
    before = await snapshot(http_client, drafts)
    request = [answer(s, "want") for s in before]
    saved = await write(http_client, request)
    assert await write(http_client, request, 409) == {
        "code": "wish_changed", "data": {"shift_id": a}
    }
    assert await snapshot(http_client, drafts) == saved
    for value in ("cannot", "want"):
        payload = {"answers": [{"shift_id": b, "answer": value}]}
        assert (await http_client.put(URL, json=payload)).status_code == 204
    await write(http_client, [answer(s, None) for s in saved], 409)
    assert await read(http_client) == {a: "want", b: "want"}


async def test_publication_blocks_retry_and_new_ask(drafts, http_client, e2e_engine):
    a, b = drafts
    request = [answer(s, "want") for s in await snapshot(http_client, drafts)]
    saved = await write(http_client, request)
    async with leader(e2e_engine) as service:
        await service.publish_week(STJERNESALEN, WEEK + timedelta(days=14), ADMIN)
    assert (await write(http_client, request, 409))["code"] == "week_published"
    await write(http_client, [answer(s, None) for s in saved], 409)
    assert await read(http_client) == {a: "want"}
    async with leader(e2e_engine) as service:
        shift = await service.repository.shift(b)
        week = await service.repository.lock_week(
            STJERNESALEN, WEEK + timedelta(days=14)
        )
        assert not await service._requests(
            [shift], {(STJERNESALEN, WEEK + timedelta(days=14)): week}
        )
        await service.unpublish_week(STJERNESALEN, WEEK + timedelta(days=14), ADMIN)
    await write(http_client, [answer(s, None) for s in saved], 409)


async def test_refusals(drafts, http_client):
    state = (await snapshot(http_client, drafts))[0]
    await write(http_client, [state, state], 422)
    await write(http_client, [dict(state, shift_id=999999)], 404)
    await write(http_client, [dict(state, volunteer_id=11)], 422)
    http_client.headers.pop("authorization")
    await write(http_client, [state], 401)


async def test_undo_second_save_only(drafts, http_client):
    a, b = drafts
    first, second = await snapshot(http_client, drafts)
    await write(http_client, [answer(first, "want")])
    saved = await write(http_client, [answer(second, "can")])
    await write(http_client, [dict(second, revision=saved[0]["revision"])])
    assert await read(http_client) == {a: "want", b: None}


async def test_competing_batches_have_one_winner(drafts, http_client, other_client):
    states = await snapshot(http_client, drafts)

    async def attempt(http, items, value):
        return await http.put(
            f"{URL}/draft", json={"answers": [answer(item, value) for item in items]}
        )

    results = await asyncio.gather(
        attempt(http_client, states, "can"),
        attempt(other_client, reversed(states), "cannot"),
    )
    assert sorted(r.status_code for r in results) == [200, 409]
    expected = "can" if results[0].status_code == 200 else "cannot"
    assert set((await read(http_client)).values()) == {expected}


async def test_scope_cancelled_and_started(drafts, e2e_engine):
    async with leader(e2e_engine) as service:
        outsider = Actor(None, volunteer_id=OLA)
        member = Actor(None, volunteer_id=KARI)
        with pytest.raises(NotPermittedError):
            await service.draft_wishes(KARI, drafts, outsider)
        with pytest.raises(NotFoundError):
            await service.draft_wishes(OLA, drafts, outsider)
        await service.repository.cancel_shift(drafts[1])
        with pytest.raises(ShiftCancelledError):
            await service.draft_wishes(KARI, drafts, member)
        late = mobile.ShiftsService(
            service.repository, clock=lambda: mobile.NOW + timedelta(days=40)
        )
        with pytest.raises(ShiftStartedError):
            await late.draft_wishes(KARI, drafts[:1], member)


@pytest.mark.parametrize("route", ["snapshot", "draft"])
async def test_hidden_and_missing_have_identical_batch_errors(
    drafts, http_client, e2e_engine, route
):
    visible, hidden = sorted(drafts)
    absent = hidden + 10000
    state = (await snapshot(http_client, drafts))[0]

    async def refused(ids):
        if route == "snapshot":
            response = await http_client.post(
                f"{URL}/snapshot", json={"shift_ids": ids}
            )
            assert response.status_code == 404
            return response.json()
        return await write(http_client, [dict(state, shift_id=i) for i in ids], 404)

    async with e2e_engine.begin() as conn:
        await conn.execute(
            text("UPDATE public.shifts SET group_id=3 WHERE id=:id"), {"id": hidden}
        )
    expected = await refused([hidden])
    assert expected["data"]["item_id"] == hidden
    assert await refused([absent, hidden]) == expected
    async with leader(e2e_engine) as service:
        await service.repository.cancel_shift(visible)
    assert await refused([visible, hidden]) == expected
    assert await refused([visible, hidden, absent]) == expected
    async with e2e_engine.begin() as conn:
        await conn.execute(
            text("DELETE FROM public.shifts WHERE id=:id"), {"id": hidden}
        )
    assert await refused([visible, hidden, absent]) == expected


async def test_legacy_batch_waiting_on_publication_cannot_become_an_ask(
    drafts, http_client, e2e_engine
):
    a, b = drafts
    monday = WEEK + timedelta(days=14)
    payload = {"answers": [{"shift_id": sid, "answer": "want"} for sid in drafts]}
    # The publisher holds both locks. An old writer waits for the Wish lock after
    # reading draft. A guarded writer must notice the Week changed before saving.
    async with asyncio.timeout(15):
        async with asyncio.TaskGroup() as tasks:
            async with leader(e2e_engine) as service:
                await service.publish_week(STJERNESALEN, monday, ADMIN)
                await service.repository.lock_wishes(KARI)
                save = tasks.create_task(http_client.put(URL, json=payload))
                blocked = text("""
                    SELECT EXISTS (
                        SELECT FROM pg_stat_activity
                        WHERE datname=current_database()
                        AND pg_backend_pid() = ANY(pg_blocking_pids(pid))
                    )
                """)
                while not (await service.repository.fetch_one_mapping(blocked))[
                    "exists"
                ]:
                    assert not save.done(), "legacy writer did not wait for publication"
                    await asyncio.sleep(0.02)
    assert save.result().status_code == 409
    assert await read(http_client) == {a: None}
    async with leader(e2e_engine) as service:
        repo = service.repository
        assert not await repo.wishes({KARI}, [a, b])
        board = await service.get_week(STJERNESALEN, monday, ADMIN)
        shift = next(s for s in board.shifts if s.shift_id == b)
        assert not shift.requested_by and not shift.ask_revisions
    # An explicit post-publication request is still allowed.
    response = await http_client.put(URL, json={"answers": [payload["answers"][1]]})
    assert response.status_code == 204
    async with leader(e2e_engine) as service:
        board = await service.get_week(STJERNESALEN, monday, ADMIN)
        shift = next(s for s in board.shifts if s.shift_id == b)
        assert shift.requested_by == [KARI]
        assert set(shift.ask_revisions) == {KARI}
