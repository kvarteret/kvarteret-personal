"""The leader API through the real service on migrated PostgreSQL: a leader reads the board,
places someone with the week version, and is told when someone else changed the week."""

from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.roles import UserRole
from app.db.session import reset_request_session, set_request_session
from app.dependencies import get_current_user, get_shifts_service
from app.main import create_app
from tests.e2e.conftest import requires_e2e_database
from tests.e2e.test_shifts_service import (
    KARI,
    OLA,
    STJERNESALEN,
    WEEK,
    _places,
    _seed,
    _service,
    _setup_stjernesalen,
)

pytestmark = requires_e2e_database

BASE = "/api/v1/shifts"
WRITE = {"X-Skiftlista-Client": "leader-page"}


@pytest_asyncio.fixture
async def places(e2e_engine, clean_database):
    async with e2e_engine.begin() as conn:
        await conn.execute(text("TRUNCATE public.shift_venues, public.courses RESTART IDENTITY CASCADE"))
    # Committed before the test, so the app's own database sessions see it.
    async with AsyncSession(e2e_engine) as session, session.begin():
        token = set_request_session(session)
        try:
            await _seed(session)
            await _setup_stjernesalen(_service())
            found = await _places(_service())
        finally:
            reset_request_session(token)
    return found


@pytest_asyncio.fixture
async def client():
    app = create_app()
    admin = SimpleNamespace(
        auth_user_id=uuid4(), user_account_id=1, username="admin", email="admin@example.dev",
        display_name="Admin", role=UserRole.ADMIN, is_impersonated=False,
    )
    app.dependency_overrides[get_current_user] = lambda: admin
    app.dependency_overrides[get_shifts_service] = _service
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as http:
        yield http
    await app.state.container.database_runtime_manager.aclose()


async def test_a_leader_reads_the_board_and_places_with_the_week_version(places, client) -> None:
    week_url = f"{BASE}/groups/{STJERNESALEN}/weeks/{WEEK.isoformat()}"
    board = await client.get(week_url)
    assert board.status_code == 200
    version = board.json()["version"]
    assert board.headers["etag"] == f'"{version}"'
    assert [p["place_kind"] for p in board.json()["shifts"][0]["places"]] == [
        "skiftleder", "skjenker", "skjenker",
    ]

    place_url = f"{BASE}/places/{places['skjenker1']}/placements"
    payload = {"volunteer_id": KARI}
    refused = await client.post(place_url, json=payload)
    assert refused.status_code == 403

    placed = await client.post(place_url, json=payload, headers={**WRITE, "If-Match": str(version)})
    assert placed.status_code == 201
    assert placed.headers["etag"] == f'"{version + 1}"'

    # Another leader still holds the old version: refused, with the new one. Ola, from
    # Grøndahls, would be allowed; only the version stops it.
    stale = await client.post(
        f"{BASE}/places/{places['skjenker2']}/placements",
        json={"volunteer_id": OLA},
        headers={**WRITE, "If-Match": str(version)},
    )
    assert stale.status_code == 409
    assert stale.json() == {"code": "week_changed", "data": {"version": version + 1}}

    # With the version from the last answer, the next change needs no new read of the week.
    fresh = await client.post(
        f"{BASE}/places/{places['skjenker2']}/placements",
        json={"volunteer_id": OLA},
        headers={**WRITE, "If-Match": placed.headers["etag"]},
    )
    assert fresh.status_code == 201

    board = (await client.get(week_url)).json()
    assert board["version"] == version + 2
    names = [p["name"] for place in board["shifts"][0]["places"] for p in place["placements"]]
    assert names == ["Kari B", "Ola N"]

    pool = (await client.get(f"{week_url}/pool")).json()
    assert {m["volunteer_id"] for m in pool} >= {KARI, 12}


async def test_copying_and_absence_check_the_week_version(places, client) -> None:
    week_url = f"{BASE}/groups/{STJERNESALEN}/weeks/{WEEK.isoformat()}"
    stale = {**WRITE, "If-Match": "999"}
    placed = await client.post(
        f"{BASE}/places/{places['skjenker1']}/placements", json={"volunteer_id": KARI}, headers=WRITE
    )
    absence_url = f"{BASE}/placements/{placed.json()['placement']['placement_id']}/absence"

    for refused in (
        await client.post(f"{week_url}/copy", json={"from_week": "2027-01-18"}, headers=stale),
        await client.post(absence_url, headers=stale),
        await client.delete(absence_url, headers=stale),
    ):
        assert refused.status_code == 409
        assert refused.json() == {"code": "week_changed", "data": {"version": 1}}

    current = {**WRITE, "If-Match": placed.headers["etag"]}
    reported = await client.post(absence_url, headers=current)
    assert reported.status_code == 200
    copied = await client.post(
        f"{week_url}/copy",
        json={"from_week": "2027-01-18"},
        headers={**WRITE, "If-Match": reported.headers["etag"]},
    )
    assert copied.status_code == 200


async def test_a_time_without_a_time_zone_is_a_wrong_value(places, client) -> None:
    placed = await client.post(
        f"{BASE}/places/{places['skjenker1']}/placements", json={"volunteer_id": KARI}, headers=WRITE
    )
    times_url = f"{BASE}/placements/{placed.json()['placement']['placement_id']}/times"

    refused = await client.put(times_url, json={"arrives_at": "2027-01-15T21:00:00"}, headers=WRITE)
    allowed = await client.put(
        times_url, json={"arrives_at": "2027-01-15T21:00:00+01:00"}, headers=WRITE
    )

    assert refused.status_code == 422
    assert allowed.status_code == 200


async def test_leader_numbers_future_shifts_only(places, client) -> None:
    path = f"{BASE}/groups/{STJERNESALEN}/templates"
    template = (await client.get(path)).json()[0]
    assert template["shift_number"] == 1 and template["number_override"] is None
    url = f"{path}/{template['template_id']}/number"
    for extra in ({}, {"expected_weekday": -1}, {"expected_weekday": 7}, {"expected_weekday": True}):
        invalid = {"number": 2, "expected": None, **extra}
        assert (await client.put(url, headers=WRITE, json=invalid)).status_code == 422
    change = {"number": 2, "expected": None, "expected_weekday": template["weekday"]}
    assert (await client.put(url, json=change)).status_code == 403
    response = await client.put(url, headers=WRITE, json=change)
    assert response.status_code == 200
    row = response.json()[0]
    assert row["shift_number"] == row["number_override"] == 2
    saved = await client.put(f"{path}/{row['template_id']}", headers=WRITE, json=template)
    assert saved.json()["number_override"] == 2
    reset = await client.put(url, headers=WRITE, json={**change, "number": None, "expected": 2})
    assert reset.json()[0]["shift_number"] == 1
