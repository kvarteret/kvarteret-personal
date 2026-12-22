"""Opening support does not enrol a Volunteer in a Bar."""

import httpx
from sqlalchemy import text

from app.dependencies import get_shifts_service
from app.main import create_app
from tests.e2e.test_shifts_service import STJERNESALEN, WEEK, _service
from tests.e2e.conftest import requires_e2e_database
from tests.e2e.test_leader_shifts_api import BASE, WRITE

from tests.e2e.test_leader_shifts_api import client, places  # noqa: F401

pytestmark = requires_e2e_database


async def test_planner_finds_only_the_named_outside_helper(e2e_engine, places, client):  # noqa: F811
    async with e2e_engine.begin() as conn:
        await conn.execute(text("""
            INSERT INTO public.groups (id, slug, name, is_active, active_through_semester)
            VALUES (4, 'hovedstyret', 'Hovedstyret', true, 20271)
        """))
        await conn.execute(text("UPDATE public.assignment_roles SET group_id=4 WHERE id=2"))
        await conn.execute(text("UPDATE public.role_assignments SET group_id=4 WHERE volunteer_id=11"))

    url = f"{BASE}/places/{places['skjenker1']}/helpers"
    result = await client.post(url, headers=WRITE, json={"name": "Ola N"})
    assert result.status_code == 200
    assert result.json() == [{"volunteer_id": 11, "name": "Ola N"}]
    for invalid in ("", "a" * 201):
        assert (await client.post(url, headers=WRITE, json={"name": invalid})).status_code == 422
    for name in ("Ola", "%", "Kari B"):
        assert (await client.post(url, headers=WRITE, json={"name": name})).json() == []
    assert (await client.post(url, json={"name": "Ola N"})).status_code == 403

    place = url.removesuffix("helpers") + "placements"
    refused = await client.post(place, headers=WRITE, json={"volunteer_id": 11})
    assert "confirmation_required" in refused.text
    placed = await client.post(place, headers=WRITE, json={"volunteer_id": 11, "override": True})
    assert placed.status_code == 201
    assert (await client.post(url, headers=WRITE, json={"name": "Ola N"})).json() == []
    teammate = f"{BASE}/places/{places['skjenker2']}/placements"
    assert (await client.post(teammate, headers=WRITE, json={"volunteer_id": 10})).status_code == 201
    app = create_app()
    app.dependency_overrides[get_shifts_service] = _service
    token = app.state.container.mobile_card_service.sessions.build_token({"person_id": 11})
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test",
        headers={"Authorization": f"Bearer {token}"},
    ) as mobile:
        mine = "/api/v1/mobile-card/shifts/placements"
        assert (await mobile.get(mine)).json() == []
        week = f"{BASE}/groups/{STJERNESALEN}/weeks/{WEEK.isoformat()}"
        assert (await client.post(f"{week}/publish", headers=WRITE)).is_success
        assert "teammates" not in (await mobile.get(mine)).json()[0]
        released = (await mobile.get(mine, params={"include_teammates": True})).json()
        assert [row["teammates"] for row in released] == [["Kari B"]]
        assert (await mobile.get("/api/v1/mobile-card/shifts/groups")).json() == []
        assert (await client.post(f"{week}/unpublish", headers=WRITE)).is_success
        assert (await mobile.get(mine, params={"include_teammates": True})).json() == []
    await app.state.container.database_runtime_manager.aclose()
