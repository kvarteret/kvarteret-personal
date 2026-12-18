import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.config import Settings
from app.dependencies import get_shifts_service
from app.domain.shifts.models import DeletedMessages
from app.internal.router import get_settings, router
from app.observability import sanitize_fields

PATH = "/internal/cron/delete-old-shift-messages"


def _client(secret: str | None, service: AsyncMock) -> TestClient:
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_settings] = lambda: Settings(cron_secret=secret)
    app.dependency_overrides[get_shifts_service] = lambda: service
    return TestClient(app)


@pytest.mark.parametrize("secret,authorization", [
    (None, None), (None, "Bearer None"), ("cron-test", None), ("cron-test", "Bearer wrong"),
])
def test_the_job_is_refused_without_the_cron_secret(secret, authorization) -> None:
    service = AsyncMock()
    response = _client(secret, service).get(
        PATH, headers={"Authorization": authorization} if authorization else {}
    )
    assert response.status_code == 401
    service.delete_old_messages.assert_not_called()


def test_the_job_answers_with_counts_only() -> None:
    service = AsyncMock()
    service.delete_old_messages.return_value = DeletedMessages(absence_messages=3, week_notes=2)
    response = _client("cron-test", service).get(
        PATH, headers={"Authorization": "Bearer cron-test"}
    )
    assert response.status_code == 200
    assert response.json() == {"absence_messages": 3, "week_notes": 2}


def test_the_job_runs_every_day() -> None:
    crons = json.loads(Path("vercel.json").read_text())["crons"]
    assert [c["schedule"] for c in crons if c["path"] == PATH] == ["30 3 * * *"]


def test_the_log_keeps_the_counts_and_nothing_else() -> None:
    fields = {"absences_cleared": 3, "notes_cleared": 2, "absence_message": "syk", "note": "eksamen"}
    assert sanitize_fields("shifts.old_messages.deleted", fields) == {
        "absences_cleared": 3, "notes_cleared": 2,
    }
