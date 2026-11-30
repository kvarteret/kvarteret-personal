from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from uuid import uuid4
from unittest.mock import AsyncMock

import pytest

from app.domain.admin_accounts.service import AdminAccountsService

from fastapi import Request
from fastapi.testclient import TestClient

from app.api.request_auth import (
    VerifiedVolunteerProspectRequest,
    require_signed_volunteer_prospect,
)
from app.auth.roles import UserRole
from app.dependencies import (
    get_email_outbox_service,
    get_rate_limiter,
    get_volunteer_applications_service,
    get_volunteers_service,
)
from app.db.rate_limit import InMemoryRateLimiter
from app.main import create_app
from app.web.routes.volunteer_applications.pages import _build_promotion_group_options
from app.domain.volunteer_applications.models import (
    PublicProspectRegistrationInput,
    RecentVolunteerRegistrationItem,
    RecentVolunteerRegistrationPage,
    VolunteerAlreadyExistsError,
    VolunteerApplicationDetail,
    VolunteerApplicationFriendRelationship,
    VolunteerApplicationListItem,
    VolunteerApplicationInvite,
)
from app.domain.volunteers.models import AssignmentRoleOption, GroupOption
from tests.support.helpers import make_authenticated_user, override_authenticated_user


async def _verified_test_prospect_request(
    request: Request,
) -> VerifiedVolunteerProspectRequest:
    return VerifiedVolunteerProspectRequest(
        body=await request.body(),
        idempotency_key=uuid4(),
        client_key="v1=" + "0" * 64,
        signature_version="v2",
    )


class FakeVolunteerApplicationsService:
    def __init__(self) -> None:
        self.detail_status = "trial"
        self.detail_promoted_volunteer_id: int | None = None
        self.deleted_registration_ids: list[int] = []
        self.created_invites: list[dict[str, int | str | None]] = []
        self.public_prospect_calls: list[dict[str, object | None]] = []
        self.resent_registration_ids: list[int] = []
        self.recent_registration_calls: list[dict[str, object | None]] = []
        self.submission_calls: list[dict[str, object | None]] = []
        self.approval_calls: list[dict[str, object | None]] = []
        self.volunteer_applications = [
            VolunteerApplicationListItem(
                registration_id=7,
                token="token-123",
                email="registrant@example.com",
                created_at=datetime(2026, 3, 13, tzinfo=UTC),
                submitted=True,
                source="invite",
                status=self.detail_status,
                pending_volunteer_id=8,
                first_name="Sample",
                last_name="Registrant",
                phone="00000000",
                study_institution=None,
                background_details=None,
                initial_group_id=3,
                initial_group_name="Bar",
                initial_role_id=9,
                initial_role_name="Skiftleder",
            )
        ]
        self.recent_registration_pages = {
            None: RecentVolunteerRegistrationPage(
                items=[
                    RecentVolunteerRegistrationItem(
                        volunteer_id=12,
                        first_name="Ny",
                        last_name="Frivillig",
                        full_name="Ny Frivillig",
                        email="ny@example.com",
                        phone="+4799999999",
                        created_at=datetime(2026, 3, 15, tzinfo=UTC),
                        latest_group_name="Bar",
                        latest_role_name="Skiftleder",
                        latest_semester_code=20261,
                        latest_semester_label="Vår 2026",
                    )
                ],
                limit=20,
                cursor=None,
                next_cursor="12",
            ),
            "12": RecentVolunteerRegistrationPage(
                items=[
                    RecentVolunteerRegistrationItem(
                        volunteer_id=11,
                        first_name="Eldre",
                        last_name="Frivillig",
                        full_name="Eldre Frivillig",
                        email="eldre@example.com",
                        phone=None,
                        created_at=datetime(2026, 3, 14, tzinfo=UTC),
                        latest_group_name=None,
                        latest_role_name=None,
                        latest_semester_code=None,
                        latest_semester_label=None,
                    )
                ],
                limit=20,
                cursor="12",
                next_cursor=None,
            ),
        }
    async def create_volunteer_application_invitation(
        self,
        email: str,
        *,
        base_url: str | None = None,
        initial_group_id: int | None = None,
        initial_role_id: int | None = None,
        actor_user_account_id: int | None = None,
    ) -> VolunteerApplicationInvite:
        self.created_invites.append(
            {
                "email": email,
                "base_url": base_url,
                "initial_group_id": initial_group_id,
                "initial_role_id": initial_role_id,
            }
        )
        return VolunteerApplicationInvite(
            7,
            "token-123",
            email,
            datetime(2026, 3, 13, tzinfo=UTC),
            initial_group_id=initial_group_id,
            initial_group_name="Bar" if initial_group_id else None,
            initial_role_id=initial_role_id,
            initial_role_name="Skiftleder" if initial_role_id else None,
        )

    async def create_public_prospect_registration(
        self,
        registration: PublicProspectRegistrationInput,
        *,
        base_url: str | None = None,
        idempotency_key=None,
        request_hash: str | None = None,
    ) -> VolunteerApplicationDetail:
        self.public_prospect_calls.append(
            {
                "full_name": registration.full_name,
                "email": registration.email,
                "phone": registration.phone,
                "study_institution": registration.study_institution,
                "background_details": registration.background_details,
                "first_choice_group_slug": registration.first_choice_group_slug,
                "second_choice_group_slug": registration.second_choice_group_slug,
                "friend_emails": registration.friend_emails,
                "base_url": base_url,
            }
        )
        return VolunteerApplicationDetail(
            registration_id=55,
            token="prospect-token",
            email=registration.email,
            created_at=datetime(2026, 4, 9, tzinfo=UTC),
            submitted=True,
            source="public_signup",
            status="new",
            pending_volunteer_id=17,
            first_name="Test",
            last_name="Person",
            phone=registration.phone,
            birth_date=None,
            gender=None,
            address=None,
            postal_code=None,
            photo_sha1=None,
            photo_filetype=None,
            photo_url=None,
            study_institution=registration.study_institution,
            background_details=registration.background_details,
            first_choice_group_name="Skjenkegruppen",
            second_choice_group_name=None,
        )

    async def list_volunteer_applications(
        self,
        query: str | None = None,
        application_status: str | None = None,
        group_id: int | None = None,
        group_ids: list[int] | None = None,
    ) -> list[VolunteerApplicationListItem]:
        selected_ids = set(group_ids or []) | ({group_id} if group_id else set())
        if not selected_ids:
            return list(self.volunteer_applications)
        return [
            application
            for application in self.volunteer_applications
            if selected_ids.intersection({
                application.initial_group_id,
                application.first_choice_group_id,
                application.second_choice_group_id,
            })
        ]

    async def list_recent_volunteer_registrations_page(
        self,
        limit: int = 20,
        cursor: str | None = None,
    ) -> RecentVolunteerRegistrationPage:
        self.recent_registration_calls.append({"limit": limit, "cursor": cursor})
        return self.recent_registration_pages[cursor]

    async def count_pending_volunteer_applications(self) -> int:
        return 1

    async def get_volunteer_application_detail(self, registration_id: int) -> VolunteerApplicationDetail | None:
        return await self.get_volunteer_application_by_token("token-123")

    async def get_volunteer_application_by_token(self, token: str) -> VolunteerApplicationDetail | None:
        if token != "token-123":
            return None
        return VolunteerApplicationDetail(
            registration_id=7,
            token="token-123",
            email="registrant@example.com",
            created_at=datetime(2026, 3, 13, tzinfo=UTC),
            submitted=True,
            source="invite",
            status=self.detail_status,
            pending_volunteer_id=8,
            first_name="Sample",
            last_name="Registrant",
            phone="00000000",
            birth_date=date(1815, 12, 10),
            gender="K",
            address="Example address",
            postal_code="0000",
            photo_sha1="abc123",
            photo_filetype="jpg",
            photo_url="/media/photos/abc123.jpg?token=test",
            study_institution=None,
            background_details=None,
            initial_group_id=3,
            initial_group_name="Bar",
            initial_role_id=9,
            initial_role_name="Skiftleder",
            first_choice_group_id=3,
            first_choice_group_name="Halvtimen",
            second_choice_group_id=3,
            second_choice_group_name="Grøndahls",
            promoted_volunteer_id=self.detail_promoted_volunteer_id,
        )

    async def submit_volunteer_application(
        self,
        token,
        submission,
        *,
        base_url: str | None = None,
        photo_filename: str | None = None,
        photo_content: bytes | None = None,
        photo_content_type: str | None = None,
    ):
        self.submission_calls.append(
            {
                "token": token,
                "base_url": base_url,
                "photo_filename": photo_filename,
                "photo_content": photo_content,
                "photo_content_type": photo_content_type,
            }
        )
        return await self.get_volunteer_application_by_token(token)

    async def approve_volunteer_application(
        self,
        registration_id: int,
        *,
        accepted_group_id: int | None = None,
        accepted_role_id: int | None = None,
        assignment_year: int | None = None,
        assignment_term: int | None = None,
        contract_signed: bool = True,
        base_url: str | None = None,
        actor_user_account_id: int | None = None,
    ) -> int:
        self.approval_calls.append(
            {
                "registration_id": registration_id,
                "accepted_group_id": accepted_group_id,
                "accepted_role_id": accepted_role_id,
                "assignment_year": assignment_year,
                "assignment_term": assignment_term,
                "contract_signed": contract_signed,
            }
        )
        return 12

    async def mark_contacted(self, registration_id: int, *, actor_user_account_id=None):
        self.detail_status = "contacted"
        detail = await self.get_volunteer_application_detail(registration_id)
        assert detail is not None
        return detail

    async def start_trial(self, registration_id: int, *, base_url=None, actor_user_account_id=None):
        self.detail_status = "trial"
        detail = await self.get_volunteer_application_detail(registration_id)
        assert detail is not None
        return detail

    async def reject_volunteer_application(self, registration_id: int, *, actor_user_account_id=None):
        self.detail_status = "not_volunteer"
        detail = await self.get_volunteer_application_detail(registration_id)
        assert detail is not None
        return detail

    async def reopen_volunteer_application(self, registration_id: int, *, actor_user_account_id=None):
        self.detail_status = "contacted"
        detail = await self.get_volunteer_application_detail(registration_id)
        assert detail is not None
        return detail

    async def resend_volunteer_application_invitation(
        self,
        registration_id: int,
        *,
        base_url: str | None = None,
        actor_user_account_id: int | None = None,
    ) -> VolunteerApplicationDetail:
        self.resent_registration_ids.append(registration_id)
        detail = await self.get_volunteer_application_detail(registration_id)
        assert detail is not None
        return detail

    async def delete_volunteer_application(
        self,
        registration_id: int,
        *,
        actor_user_account_id: int | None = None,
    ) -> None:
        self.deleted_registration_ids.append(registration_id)
        self.volunteer_applications = [
            application for application in self.volunteer_applications if application.registration_id != registration_id
        ]


class FakeEmailOutboxService:
    async def get_latest_for_registration(self, registration_id: int):
        assert registration_id == 7
        return None


class FakeVolunteersService:
    async def list_assignment_groups(self) -> list[GroupOption]:
        return [
            GroupOption(group_id=3, name="Bar", active=True),
            GroupOption(group_id=8, name="Ukjent", active=True),
            GroupOption(group_id=99, name="Ikke rekrutterer", active=False),
        ]

    async def list_assignment_roles(self, group_id: int) -> list[AssignmentRoleOption]:
        if group_id != 3:
            return []
        return [AssignmentRoleOption(role_id=9, group_id=3, role_name="Skiftleder", pingvin_points=5)]


class DuplicateApprovalVolunteerApplicationsService(FakeVolunteerApplicationsService):
    async def approve_volunteer_application(
        self,
        registration_id: int,
        *,
        accepted_group_id: int | None = None,
        accepted_role_id: int | None = None,
        assignment_year: int | None = None,
        assignment_term: int | None = None,
        contract_signed: bool = True,
        base_url: str | None = None,
        actor_user_account_id: int | None = None,
    ) -> int:
        raise VolunteerAlreadyExistsError(10017, "duplicate@example.test")


class DuplicateInviteVolunteerApplicationsService(FakeVolunteerApplicationsService):
    async def create_volunteer_application_invitation(
        self,
        email: str,
        *,
        base_url: str | None = None,
        initial_group_id: int | None = None,
        initial_role_id: int | None = None,
        actor_user_account_id: int | None = None,
    ) -> VolunteerApplicationInvite:
        raise VolunteerAlreadyExistsError(10017, email)


class InvalidPhoneVolunteerApplicationsService(FakeVolunteerApplicationsService):
    async def submit_volunteer_application(
        self,
        token,
        submission,
        *,
        base_url: str | None = None,
        photo_filename: str | None = None,
        photo_content: bytes | None = None,
        photo_content_type: str | None = None,
    ):
        from app.domain.volunteer_applications.service import VolunteerApplicationValidationError

        raise VolunteerApplicationValidationError("Skriv inn et gyldig telefonnummer.")


class NoPhotoVolunteerApplicationsService(FakeVolunteerApplicationsService):
    async def get_volunteer_application_by_token(self, token: str) -> VolunteerApplicationDetail | None:
        detail = await super().get_volunteer_application_by_token(token)
        if detail is None:
            return None
        detail.photo_sha1 = None
        detail.photo_filetype = None
        detail.photo_url = None
        return detail


class MissingPhotoVolunteerApplicationsService(FakeVolunteerApplicationsService):
    async def submit_volunteer_application(
        self,
        token,
        submission,
        *,
        base_url: str | None = None,
        photo_filename: str | None = None,
        photo_content: bytes | None = None,
        photo_content_type: str | None = None,
    ):
        from app.domain.volunteer_applications.service import VolunteerApplicationValidationError

        raise VolunteerApplicationValidationError("Profilbilde er påkrevd.")


def test_volunteer_application_pages_render() -> None:
    app = create_app()
    override_authenticated_user(app, make_authenticated_user())
    app.dependency_overrides[get_volunteer_applications_service] = lambda: FakeVolunteerApplicationsService()
    app.dependency_overrides[get_volunteers_service] = lambda: FakeVolunteersService()
    client = TestClient(app)

    admin_response = client.get("/volunteer-applications")
    public_response = client.get("/apply/token-123")
    submitted_response = client.get("/apply/token-123/submitted")

    assert admin_response.status_code == 200
    assert "Søknader" in admin_response.text
    assert "Opprett invitasjon" in admin_response.text
    assert '<details class="app-panel">' in admin_response.text
    assert 'x-show="inviteOpen"' not in admin_response.text
    assert "13.03.2026 01:00" in admin_response.text
    assert 'name="application_status"' not in admin_response.text
    assert "Dra kort mellom kolonnene" not in admin_response.text
    assert "Ingen valgt = alle grupper" not in admin_response.text
    assert "max-w-screen-2xl" in admin_response.text
    assert 'name="group_id"' in admin_response.text
    assert '<option value="3">Bar</option>' in admin_response.text
    assert '<option value="99">Ikke rekrutterer</option>' not in admin_response.text
    assert "Siste nye frivillige" in admin_response.text
    assert "Ny Frivillig" in admin_response.text
    assert 'hx-get="/volunteer-applications/recent-registrations"' in admin_response.text
    assert public_response.status_code == 200
    assert "Complete your details" in public_response.text
    assert 'lang="en"' in public_response.text
    assert "Woman" in public_response.text
    assert "Accept-Language" in public_response.headers.get("vary", "")
    assert submitted_response.status_code == 200
    assert "Your application has been received" in submitted_response.text
    assert "do not need to submit again" in submitted_response.text
    assert 'enctype="multipart/form-data"' in public_response.text
    assert 'hx-boost="false"' in public_response.text
    assert 'name="profile_photo"' in public_response.text
    assert 'name="csrf_token"' in public_response.text
    assert "data-photo-input" in public_response.text
    assert "data-photo-preview" in public_response.text
    assert 'src="/media/photos/abc123.jpg?token=test"' in public_response.text
    assert "URL.createObjectURL(file)" in public_response.text
    assert 'pattern="\\+[1-9][0-9]{7,14}"' not in public_response.text
    assert 'placeholder="91234567"' in public_response.text
    assert 'name="profile_photo"' in public_response.text


def test_volunteer_application_group_filter_only_lists_active_groups() -> None:
    app = create_app()
    override_authenticated_user(app, make_authenticated_user())
    app.dependency_overrides[get_volunteer_applications_service] = lambda: FakeVolunteerApplicationsService()
    app.dependency_overrides[get_volunteers_service] = lambda: FakeVolunteersService()
    client = TestClient(app)

    response = client.get("/volunteer-applications")

    assert response.status_code == 200
    assert '<option value="3">Bar</option>' in response.text
    assert '<option value="8">Ukjent</option>' in response.text
    assert '<option value="99">Ikke rekrutterer</option>' not in response.text


def test_volunteer_applications_can_be_filtered_by_group() -> None:
    app = create_app()
    override_authenticated_user(app, make_authenticated_user())
    volunteer_applications_service = FakeVolunteerApplicationsService()
    volunteer_applications_service.volunteer_applications[0].second_choice_group_id = 8
    volunteer_applications_service.volunteer_applications[0].second_choice_group_name = "Ukjent"
    app.dependency_overrides[get_volunteer_applications_service] = lambda: volunteer_applications_service
    app.dependency_overrides[get_volunteers_service] = lambda: FakeVolunteersService()
    client = TestClient(app)

    initial_group_response = client.get("/volunteer-applications?group_id=3")
    choice_group_response = client.get("/volunteer-applications?group_id=8")
    non_matching_response = client.get("/volunteer-applications?group_id=99")

    assert initial_group_response.status_code == 200
    assert "registrant@example.com" in initial_group_response.text
    assert '<option value="3" selected>Bar</option>' in initial_group_response.text
    assert choice_group_response.status_code == 200
    assert "registrant@example.com" in choice_group_response.text
    assert '<option value="8" selected>Ukjent</option>' in choice_group_response.text
    assert non_matching_response.status_code == 200
    assert "registrant@example.com" not in non_matching_response.text
    assert "Ingen søknader passer filtrene." in non_matching_response.text


def test_volunteer_application_pages_render_in_norwegian_when_browser_prefers_norwegian() -> None:
    app = create_app()
    override_authenticated_user(app, make_authenticated_user())
    app.dependency_overrides[get_volunteer_applications_service] = lambda: FakeVolunteerApplicationsService()
    app.dependency_overrides[get_volunteers_service] = lambda: FakeVolunteersService()
    client = TestClient(app)

    response = client.get("/apply/token-123", headers={"Accept-Language": "nb-NO,nb;q=0.9,en;q=0.8"})

    assert response.status_code == 200
    assert "Fullfør dine detaljer" in response.text
    assert 'lang="nb"' in response.text
    assert "Kvinne" in response.text


def test_volunteer_application_pages_fallback_to_english_for_non_norwegian_browsers() -> None:
    app = create_app()
    override_authenticated_user(app, make_authenticated_user())
    app.dependency_overrides[get_volunteer_applications_service] = lambda: FakeVolunteerApplicationsService()
    app.dependency_overrides[get_volunteers_service] = lambda: FakeVolunteersService()
    client = TestClient(app)

    response = client.get("/apply/token-123", headers={"Accept-Language": "fr-FR,fr;q=0.9"})

    assert response.status_code == 200
    assert "Complete your details" in response.text
    assert 'lang="en"' in response.text


def test_volunteer_application_form_requires_photo_when_none_exists() -> None:
    app = create_app()
    override_authenticated_user(app, make_authenticated_user())
    app.dependency_overrides[get_volunteer_applications_service] = lambda: NoPhotoVolunteerApplicationsService()
    app.dependency_overrides[get_volunteers_service] = lambda: FakeVolunteersService()
    client = TestClient(app)

    response = client.get("/apply/token-123")

    assert response.status_code == 200
    assert 'name="profile_photo"' in response.text
    assert 'name="profile_photo"' in response.text and "required" in response.text


def test_volunteer_application_form_requires_core_profile_fields() -> None:
    app = create_app()
    override_authenticated_user(app, None)
    app.dependency_overrides[get_volunteer_applications_service] = lambda: (
        FakeVolunteerApplicationsService()
    )
    client = TestClient(app)

    response = client.get("/apply/token-123")

    assert response.status_code == 200
    for field_name in ("birth_date", "address", "postal_code"):
        field = response.text.split(f'name="{field_name}"', 1)[1].split(">", 1)[0]
        assert "required" in field


def test_volunteer_application_detail_page_renders_full_preview() -> None:
    app = create_app()
    override_authenticated_user(app, make_authenticated_user())
    app.dependency_overrides[get_volunteer_applications_service] = lambda: FakeVolunteerApplicationsService()
    app.dependency_overrides[get_volunteers_service] = lambda: FakeVolunteersService()
    app.dependency_overrides[get_email_outbox_service] = lambda: FakeEmailOutboxService()
    client = TestClient(app)

    response = client.get("/volunteer-applications/7")

    assert response.status_code == 200
    assert "Søkerprofil" in response.text
    assert "Sendt inn 13.03.2026 01:00" in response.text
    assert "Registrering" in response.text
    assert "registrant@example.com" in response.text
    assert "Oppgrader til frivillig" in response.text
    assert "Registrer det første vervet" not in response.text
    assert 'name="assignment_year"' in response.text
    assert 'name="assignment_term"' in response.text
    assert 'name="accepted_group_id"' in response.text
    assert 'name="accepted_role_id"' in response.text
    assert "Lagre endringer" not in response.text
    assert "På prøve" in response.text
    assert ">Endre</button>" not in response.text
    assert '<dl class="grid gap-5 md:grid-cols-2">' in response.text
    assert 'x-data="{ editing: false }"' not in response.text
    assert "Første valg" in response.text
    assert "Andre valg" in response.text
    assert "Halvtimen" in response.text
    assert "Grøndahls" in response.text
    assert "Komitéønsker" not in response.text
    assert "Lenke" not in response.text


def test_incomplete_profile_disables_promotion_control() -> None:
    class IncompleteProfileService(FakeVolunteerApplicationsService):
        async def get_volunteer_application_detail(
            self, registration_id: int
        ) -> VolunteerApplicationDetail | None:
            detail = await super().get_volunteer_application_detail(registration_id)
            assert detail is not None
            detail.submitted = False
            detail.photo_sha1 = None
            detail.photo_filetype = None
            return detail

    app = create_app()
    override_authenticated_user(app, make_authenticated_user())
    service = IncompleteProfileService()
    app.dependency_overrides[get_volunteer_applications_service] = lambda: service
    app.dependency_overrides[get_volunteers_service] = lambda: FakeVolunteersService()
    app.dependency_overrides[get_email_outbox_service] = lambda: FakeEmailOutboxService()
    client = TestClient(app)

    response = client.get("/volunteer-applications/7?promote=1")

    assert response.status_code == 200
    button = response.text.split("Oppgrader til frivillig", 1)[0].rsplit("<button", 1)[1]
    assert "disabled" in button
    assert "Profilen må fullføres før personen kan oppgraderes" in response.text
    assert "Mangler: profilbilde." in response.text
    assert "data-open-promotion" not in response.text


def test_promoted_application_uses_profile_badge_for_active_status() -> None:
    app = create_app()
    override_authenticated_user(app, make_authenticated_user())
    service = FakeVolunteerApplicationsService()
    service.detail_status = "volunteer"
    service.detail_promoted_volunteer_id = 12
    app.dependency_overrides[get_volunteer_applications_service] = lambda: service
    app.dependency_overrides[get_volunteers_service] = lambda: FakeVolunteersService()
    app.dependency_overrides[get_email_outbox_service] = lambda: FakeEmailOutboxService()
    client = TestClient(app)

    response = client.get("/volunteer-applications/7")

    assert response.status_code == 200
    assert '<div class="app-profile-badge">' in response.text
    assert "Aktiv frivillig" in response.text
    assert "Lagre endringer" not in response.text
    assert "Personopplysninger redigeres" not in response.text


def test_promotion_form_preserves_unchecked_contract_state() -> None:
    app = create_app()
    override_authenticated_user(app, make_authenticated_user())
    service = FakeVolunteerApplicationsService()
    app.dependency_overrides[get_volunteer_applications_service] = lambda: service
    client = TestClient(app)

    response = client.post(
        "/volunteer-applications/7/approval",
        data={
            "accepted_group_id": "3",
            "accepted_role_id": "9",
            "assignment_year": "2026",
            "assignment_term": "2",
        },
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert service.approval_calls == [
        {
            "registration_id": 7,
            "accepted_group_id": 3,
            "accepted_role_id": 9,
            "assignment_year": 2026,
            "assignment_term": 2,
            "contract_signed": False,
        }
    ]


def test_contact_trial_and_reject_actions_follow_required_order() -> None:
    app = create_app()
    override_authenticated_user(app, make_authenticated_user())
    service = FakeVolunteerApplicationsService()
    service.detail_status = "new"
    app.dependency_overrides[get_volunteer_applications_service] = lambda: service
    app.dependency_overrides[get_volunteers_service] = lambda: FakeVolunteersService()
    client = TestClient(app)

    contacted = client.post("/volunteer-applications/7/contact", follow_redirects=False)
    trial = client.post("/volunteer-applications/7/trial", follow_redirects=False)
    rejected = client.post("/volunteer-applications/7/reject", follow_redirects=False)

    assert contacted.status_code == 303
    assert trial.status_code == 303
    assert rejected.status_code == 303
    assert service.detail_status == "not_volunteer"


def test_promotion_options_exclude_metadata_only_second_choice() -> None:
    application = VolunteerApplicationDetail(
        registration_id=7,
        token="token-123",
        email="registrant@example.com",
        created_at=datetime(2026, 3, 13, tzinfo=UTC),
        submitted=True,
        source="public_signup",
        status="new",
        pending_volunteer_id=8,
        first_name="Sample",
        last_name="Registrant",
        phone="+4741234567",
        birth_date=None,
        gender=None,
        address=None,
        postal_code=None,
        photo_sha1=None,
        photo_filetype=None,
        photo_url=None,
        study_institution=None,
        background_details=None,
        initial_group_id=3,
        initial_group_name="Skjenkegruppen",
        initial_role_id=9,
        initial_role_name="Halvtimen-skjenker",
        first_choice_group_id=3,
        first_choice_group_name="Halvtimen",
        second_choice_group_id=4,
        second_choice_group_name="Grøndahls",
    )

    assert _build_promotion_group_options(application) == [
        {"group_id": 3, "name": "Skjenkegruppen"}
    ]


def test_recent_registrations_fragment_renders_next_page() -> None:
    app = create_app()
    override_authenticated_user(app, make_authenticated_user())
    volunteer_applications_service = FakeVolunteerApplicationsService()
    app.dependency_overrides[get_volunteer_applications_service] = lambda: volunteer_applications_service
    app.dependency_overrides[get_volunteers_service] = lambda: FakeVolunteersService()
    client = TestClient(app)

    response = client.get("/volunteer-applications/recent-registrations", params={"cursor": "12"})

    assert response.status_code == 200
    assert "Eldre Frivillig" in response.text
    assert "Ingen startgruppe registrert" in response.text
    assert volunteer_applications_service.recent_registration_calls == [{"limit": 10, "cursor": "12"}]


def test_recent_registrations_render_people_individually() -> None:
    app = create_app()
    override_authenticated_user(app, make_authenticated_user())
    volunteer_applications_service = FakeVolunteerApplicationsService()
    inviter = RecentVolunteerRegistrationItem(
        volunteer_id=21,
        first_name="Inviter",
        last_name="Person",
        full_name="Inviter Person",
        email="inviter@example.com",
        phone="11111111",
        created_at=datetime(2026, 5, 21, tzinfo=UTC),
        latest_group_name="Skjenkegruppen",
        latest_role_name=None,
        latest_semester_code=20261,
        latest_semester_label="Spring 2026",
        registration_id=31,
    )
    invitee = RecentVolunteerRegistrationItem(
        volunteer_id=22,
        first_name="Invitee",
        last_name="Person",
        full_name="Invitee Person",
        email="invitee@example.com",
        phone="22222222",
        created_at=datetime(2026, 5, 21, tzinfo=UTC),
        latest_group_name="Skjenkegruppen",
        latest_role_name=None,
        latest_semester_code=20261,
        latest_semester_label="Spring 2026",
        registration_id=32,
    )
    volunteer_applications_service.recent_registration_pages = {
        None: RecentVolunteerRegistrationPage(
            items=[inviter, invitee],
            limit=20,
            cursor=None,
            next_cursor=None,
        )
    }
    app.dependency_overrides[get_volunteer_applications_service] = lambda: volunteer_applications_service
    app.dependency_overrides[get_volunteers_service] = lambda: FakeVolunteersService()
    client = TestClient(app)

    response = client.get("/volunteer-applications")

    assert response.status_code == 200
    assert "Grupperegistrering" not in response.text
    assert "Komitéønsker" not in response.text
    assert response.text.count("Inviter Person") == 1
    assert response.text.count("Invitee Person") == 1


def test_group_admin_can_open_new_volunteer_page_with_all_groups() -> None:
    app = create_app()
    override_authenticated_user(app, make_authenticated_user(UserRole.GROUP_ADMIN))
    app.dependency_overrides[get_volunteer_applications_service] = lambda: FakeVolunteerApplicationsService()
    app.dependency_overrides[get_volunteers_service] = lambda: FakeVolunteersService()
    client = TestClient(app)

    response = client.get("/volunteer-applications")

    assert response.status_code == 200
    assert "Opprett invitasjon" in response.text
    assert "registrant@example.com" in response.text
    assert 'option value="3"' in response.text
    assert 'option value="8"' in response.text


def test_group_admin_can_create_invite() -> None:
    app = create_app()
    override_authenticated_user(app, make_authenticated_user(UserRole.GROUP_ADMIN))
    volunteer_applications_service = FakeVolunteerApplicationsService()
    app.dependency_overrides[get_volunteer_applications_service] = lambda: volunteer_applications_service
    app.dependency_overrides[get_volunteers_service] = lambda: FakeVolunteersService()
    client = TestClient(app)

    response = client.post(
        "/volunteer-applications",
        data={"email": "new@example.test", "group_id": "3", "role_id": "9"},
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert response.headers["location"] == "/volunteer-applications"
    assert volunteer_applications_service.created_invites == [
        {
            "email": "new@example.test",
            "base_url": "http://testserver",
            "initial_group_id": 3,
            "initial_role_id": 9,
        }
    ]


def test_group_admin_create_invite_redirects_to_existing_volunteer_on_duplicate_email() -> None:
    app = create_app()
    override_authenticated_user(app, make_authenticated_user(UserRole.GROUP_ADMIN))
    app.dependency_overrides[get_volunteer_applications_service] = lambda: DuplicateInviteVolunteerApplicationsService()
    app.dependency_overrides[get_volunteers_service] = lambda: FakeVolunteersService()
    client = TestClient(app)

    response = client.post(
        "/volunteer-applications",
        data={"email": "existing@example.test", "group_id": "3", "role_id": "9"},
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert response.headers["location"] == "/volunteers/10017"


def test_group_admin_can_create_invite_without_group() -> None:
    app = create_app()
    override_authenticated_user(app, make_authenticated_user(UserRole.GROUP_ADMIN))
    volunteer_applications_service = FakeVolunteerApplicationsService()
    app.dependency_overrides[get_volunteer_applications_service] = lambda: volunteer_applications_service
    app.dependency_overrides[get_volunteers_service] = lambda: FakeVolunteersService()
    client = TestClient(app)

    response = client.post(
        "/volunteer-applications",
        data={"email": "new@example.test"},
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert volunteer_applications_service.created_invites == [
        {
            "email": "new@example.test",
            "base_url": "http://testserver",
            "initial_group_id": None,
            "initial_role_id": None,
        }
    ]


def test_duplicate_volunteer_approval_redirects_to_existing_profile() -> None:
    app = create_app()
    override_authenticated_user(app, make_authenticated_user())
    app.dependency_overrides[get_volunteer_applications_service] = lambda: (
        DuplicateApprovalVolunteerApplicationsService()
    )
    app.dependency_overrides[get_volunteers_service] = lambda: FakeVolunteersService()
    client = TestClient(app)

    response = client.post("/volunteer-applications/7/approval", follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"] == "/volunteers/10017?duplicate_application_id=7"


def test_volunteer_application_submit_redirects_to_pending_status_page() -> None:
    app = create_app()
    override_authenticated_user(app, None)
    app.dependency_overrides[get_volunteer_applications_service] = lambda: FakeVolunteerApplicationsService()
    client = TestClient(app)

    response = client.post(
        "/apply/token-123",
        data={
            "first_name": "Sample",
            "last_name": "Registrant",
            "phone": "+4791234567",
            "birth_date": "1815-12-10",
            "gender": "K",
            "address": "Example address",
            "postal_code": "0000",
        },
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert response.headers["location"] == "/apply/token-123/submitted"


def test_volunteer_application_submit_accepts_rendered_csrf_token_with_session_cookie() -> None:
    app = create_app()
    override_authenticated_user(app, None)
    service = FakeVolunteerApplicationsService()
    app.dependency_overrides[get_volunteer_applications_service] = lambda: service
    client = TestClient(app)
    client.cookies.set(app.state.container.settings.session_cookie_name, "session-present")

    form_response = client.get("/apply/token-123")
    csrf_token = client.cookies["kvarteret_csrf"]
    assert f'name="csrf_token" type="hidden" value="{csrf_token}"' in form_response.text

    response = client.post(
        "/apply/token-123",
        data={
            "csrf_token": csrf_token,
            "last_name": "Registrant",
            "phone": "+4791234567",
            "birth_date": "1815-12-10",
            "gender": "K",
            "postal_code": "0000",
        },
        files={"profile_photo": ("avatar.png", b"fake-image", "image/png")},
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert service.submission_calls


def test_volunteer_application_submit_accepts_profile_photo_upload() -> None:
    app = create_app()
    override_authenticated_user(app, None)
    volunteer_applications_service = FakeVolunteerApplicationsService()
    app.dependency_overrides[get_volunteer_applications_service] = lambda: volunteer_applications_service
    client = TestClient(app)

    response = client.post(
        "/apply/token-123",
        data={
            "first_name": "Sample",
            "last_name": "Registrant",
            "phone": "+4791234567",
            "birth_date": "1815-12-10",
            "gender": "K",
            "address": "Example address",
            "postal_code": "0000",
        },
        files={"profile_photo": ("avatar.png", b"fake-image", "image/png")},
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert volunteer_applications_service.submission_calls == [
        {
            "token": "token-123",
            "base_url": "http://testserver",
            "photo_filename": "avatar.png",
            "photo_content": b"fake-image",
            "photo_content_type": "image/png",
        }
    ]


def test_volunteer_application_submit_rejects_profile_photo_over_40mb() -> None:
    app = create_app()
    override_authenticated_user(app, None)
    volunteer_applications_service = FakeVolunteerApplicationsService()
    app.dependency_overrides[get_volunteer_applications_service] = lambda: volunteer_applications_service
    client = TestClient(app)

    response = client.post(
        "/apply/token-123",
        data={
            "first_name": "Sample",
            "last_name": "Registrant",
            "phone": "00000000",
            "birth_date": "1815-12-10",
            "gender": "K",
            "address": "Example address",
            "postal_code": "0000",
        },
        files={"profile_photo": ("avatar.png", b"x" * (40 * 1024 * 1024 + 1), "image/png")},
        follow_redirects=False,
    )

    assert response.status_code == 413
    assert "Photos must be 40 MB or smaller." in response.text
    assert volunteer_applications_service.submission_calls == []


def test_volunteer_application_submit_rejects_invalid_phone() -> None:
    app = create_app()
    override_authenticated_user(app, None)
    app.dependency_overrides[get_volunteer_applications_service] = lambda: InvalidPhoneVolunteerApplicationsService()
    client = TestClient(app)

    response = client.post(
        "/apply/token-123",
        data={
            "first_name": "Sample",
            "last_name": "Registrant",
            "phone": "00000000",
            "birth_date": "1815-12-10",
            "gender": "K",
            "address": "Example address",
            "postal_code": "0000",
        },
        follow_redirects=False,
    )

    assert response.status_code == 400
    assert "Enter a valid phone number." in response.text


def test_volunteer_application_submit_rejects_missing_profile_photo() -> None:
    app = create_app()
    override_authenticated_user(app, None)
    app.dependency_overrides[get_volunteer_applications_service] = lambda: MissingPhotoVolunteerApplicationsService()
    client = TestClient(app)

    response = client.post(
        "/apply/token-123",
        data={
            "first_name": "Sample",
            "last_name": "Registrant",
            "phone": "+4791234567",
            "birth_date": "1815-12-10",
            "gender": "K",
            "address": "Example address",
            "postal_code": "0000",
        },
        follow_redirects=False,
    )

    assert response.status_code == 400
    assert "Profile photo is required." in response.text


def test_volunteer_application_submit_errors_render_in_norwegian_for_norwegian_browser() -> None:
    app = create_app()
    override_authenticated_user(app, None)
    app.dependency_overrides[get_volunteer_applications_service] = lambda: InvalidPhoneVolunteerApplicationsService()
    client = TestClient(app)

    response = client.post(
        "/apply/token-123",
        data={
            "first_name": "Sample",
            "last_name": "Registrant",
            "phone": "00000000",
            "birth_date": "1815-12-10",
            "gender": "K",
            "address": "Example address",
            "postal_code": "0000",
        },
        headers={"Accept-Language": "no,en;q=0.8"},
        follow_redirects=False,
    )

    assert response.status_code == 400
    assert "Skriv inn et gyldig telefonnummer." in response.text


def test_volunteer_application_delete_rerenders_list_for_htmx() -> None:
    app = create_app()
    override_authenticated_user(app, make_authenticated_user())
    volunteer_applications_service = FakeVolunteerApplicationsService()
    app.dependency_overrides[get_volunteer_applications_service] = lambda: volunteer_applications_service
    app.dependency_overrides[get_volunteers_service] = lambda: FakeVolunteersService()
    client = TestClient(app)

    response = client.delete("/volunteer-applications/7", headers={"HX-Request": "true"})

    assert response.status_code == 200
    assert volunteer_applications_service.deleted_registration_ids == [7]
    assert "registrant@example.com" not in response.text
    assert response.headers["HX-Redirect"] == "/volunteer-applications"


def test_volunteer_application_delete_redirects_from_boosted_detail_page() -> None:
    app = create_app()
    override_authenticated_user(app, make_authenticated_user())
    volunteer_applications_service = FakeVolunteerApplicationsService()
    app.dependency_overrides[get_volunteer_applications_service] = lambda: volunteer_applications_service
    app.dependency_overrides[get_volunteers_service] = lambda: FakeVolunteersService()
    client = TestClient(app)

    response = client.delete(
        "/volunteer-applications/7",
        headers={"HX-Request": "true", "HX-Boosted": "true"},
        follow_redirects=False,
    )

    assert response.status_code == 200
    assert response.headers["HX-Redirect"] == "/volunteer-applications"
    assert volunteer_applications_service.deleted_registration_ids == [7]


def test_volunteer_application_resend_redirects_and_calls_service() -> None:
    app = create_app()
    override_authenticated_user(app, make_authenticated_user())
    volunteer_applications_service = FakeVolunteerApplicationsService()
    volunteer_applications_service.volunteer_applications = [
        VolunteerApplicationListItem(
            registration_id=7,
            token="token-123",
            email="registrant@example.com",
            created_at=datetime(2026, 3, 13, tzinfo=UTC),
            submitted=False,
            source="invite",
            status="new",
            pending_volunteer_id=None,
            first_name=None,
            last_name=None,
            phone=None,
            study_institution=None,
            background_details=None,
            initial_group_id=3,
            initial_group_name="Bar",
            initial_role_id=9,
            initial_role_name="Skiftleder",
        )
    ]
    app.dependency_overrides[get_volunteer_applications_service] = lambda: volunteer_applications_service
    app.dependency_overrides[get_volunteers_service] = lambda: FakeVolunteersService()
    client = TestClient(app)

    page_response = client.get("/volunteer-applications")
    resend_response = client.post("/volunteer-applications/7/resend", follow_redirects=False)

    assert page_response.status_code == 200
    assert resend_response.status_code == 303
    assert resend_response.headers["location"] == "/volunteer-applications"
    assert volunteer_applications_service.resent_registration_ids == [7]


def test_group_admin_can_manage_any_registration() -> None:
    class OtherGroupVolunteerApplicationsService(FakeVolunteerApplicationsService):
        async def get_volunteer_application_detail(self, registration_id: int) -> VolunteerApplicationDetail | None:
            if registration_id != 8:
                return None
            return VolunteerApplicationDetail(
                registration_id=8,
                token="token-456",
                email="other@example.com",
                created_at=datetime(2026, 3, 14, tzinfo=UTC),
                submitted=True,
                source="public_signup",
                status="new",
                pending_volunteer_id=9,
                first_name="Other",
                last_name="Person",
                phone="11111111",
                birth_date=None,
                gender=None,
                address=None,
                postal_code=None,
                photo_sha1=None,
                photo_filetype=None,
                photo_url=None,
                study_institution="UiB",
                background_details=None,
                initial_group_id=8,
                initial_group_name="Ukjent",
                initial_role_id=None,
                initial_role_name=None,
            )

    app = create_app()
    override_authenticated_user(app, make_authenticated_user(UserRole.GROUP_ADMIN))
    volunteer_applications_service = OtherGroupVolunteerApplicationsService()
    volunteer_applications_service.volunteer_applications = [
        VolunteerApplicationListItem(
            registration_id=8,
            token="token-456",
            email="other@example.com",
            created_at=datetime(2026, 3, 14, tzinfo=UTC),
            submitted=True,
            source="public_signup",
            status="new",
            pending_volunteer_id=9,
            first_name="Other",
            last_name="Person",
            phone="11111111",
            study_institution="UiB",
            background_details=None,
            initial_group_id=8,
            initial_group_name="Ukjent",
            initial_role_id=None,
            initial_role_name=None,
        )
    ]
    app.dependency_overrides[get_volunteer_applications_service] = lambda: volunteer_applications_service
    app.dependency_overrides[get_volunteers_service] = lambda: FakeVolunteersService()
    client = TestClient(app)

    list_response = client.get("/volunteer-applications")
    delete_response = client.delete("/volunteer-applications/8", headers={"HX-Request": "true"})

    assert list_response.status_code == 200
    assert "other@example.com" in list_response.text
    assert delete_response.status_code == 200
    assert volunteer_applications_service.deleted_registration_ids == [8]


def test_public_prospect_api_accepts_any_valid_group_slug() -> None:
    app = create_app()
    volunteer_applications_service = FakeVolunteerApplicationsService()
    app.dependency_overrides[
        require_signed_volunteer_prospect
    ] = _verified_test_prospect_request
    app.dependency_overrides[get_rate_limiter] = lambda: InMemoryRateLimiter()
    app.dependency_overrides[get_volunteer_applications_service] = lambda: volunteer_applications_service
    client = TestClient(app)

    response = client.post(
        "/api/v1/volunteer-prospects",
        json={
            "full_name": "Test Person",
            "email": "prospect@example.com",
            "phone": "12345678",
            "study_institution": "UiB",
            "background_details": None,
            "first_choice_group_slug": "grondahls",
        },
    )

    assert response.status_code == 201
    assert response.json() == {"registrationId": 55, "registrationIds": [55]}
    assert volunteer_applications_service.public_prospect_calls == [
        {
            "full_name": "Test Person",
            "email": "prospect@example.com",
            "phone": "12345678",
            "study_institution": "UiB",
            "background_details": None,
            "first_choice_group_slug": "grondahls",
            "second_choice_group_slug": None,
            "friend_emails": [],
            "base_url": "http://testserver",
        }
    ]


def test_public_prospect_api_rejects_invalid_group_slug_syntax() -> None:
    app = create_app()
    volunteer_applications_service = FakeVolunteerApplicationsService()
    app.dependency_overrides[
        require_signed_volunteer_prospect
    ] = _verified_test_prospect_request
    app.dependency_overrides[get_rate_limiter] = lambda: InMemoryRateLimiter()
    app.dependency_overrides[get_volunteer_applications_service] = lambda: volunteer_applications_service
    client = TestClient(app)

    response = client.post(
        "/api/v1/volunteer-prospects",
        json={
            "full_name": "Test Person",
            "email": "prospect@example.com",
            "phone": "12345678",
            "study_institution": "UiB",
            "first_choice_group_slug": "../admin",
        },
    )

    assert response.status_code == 422
    assert volunteer_applications_service.public_prospect_calls == []


def test_public_prospect_api_forwards_friend_emails() -> None:
    app = create_app()
    volunteer_applications_service = FakeVolunteerApplicationsService()
    app.dependency_overrides[
        require_signed_volunteer_prospect
    ] = _verified_test_prospect_request
    app.dependency_overrides[get_rate_limiter] = lambda: InMemoryRateLimiter()
    app.dependency_overrides[get_volunteer_applications_service] = lambda: volunteer_applications_service
    client = TestClient(app)

    response = client.post(
        "/api/v1/volunteer-prospects",
        json={
            "full_name": "Test Person",
            "email": "prospect@example.com",
            "phone": "12345678",
            "study_institution": "UiB",
            "background_details": None,
            "first_choice_group_slug": "skjenkegruppen",
            "friend_emails": ["Friend@example.com", "second@example.com"],
        },
    )

    assert response.status_code == 201
    assert volunteer_applications_service.public_prospect_calls[0]["friend_emails"] == [
        "Friend@example.com",
        "second@example.com",
    ]


def test_application_board_groups_all_states_and_keeps_empty_columns() -> None:
    app = create_app()
    override_authenticated_user(app, make_authenticated_user())
    service = FakeVolunteerApplicationsService()
    states = ["new", "contacted", "trial", "volunteer", "not_volunteer"]
    service.volunteer_applications = [
        replace(service.volunteer_applications[0], registration_id=index,
                status=state, email=f"{state}@example.test")
        for index, state in enumerate(states)
    ]
    app.dependency_overrides[get_volunteer_applications_service] = lambda: service
    app.dependency_overrides[get_volunteers_service] = lambda: FakeVolunteersService()
    client = TestClient(app)

    response = client.get("/volunteer-applications?group_id=0")

    assert response.status_code == 200
    for state in states:
        column = response.text.split(f'data-application-state="{state}"', 1)[1].split("</section>", 1)[0]
        assert f"{state}@example.test" in column
        assert column.count("<article") == 1
    service.volunteer_applications = []
    response = client.get("/volunteer-applications")
    assert response.text.count('data-application-state=') == 5
    assert "Ingen søknader passer filtrene." in response.text


def test_application_board_renders_sort_controls_timestamps_and_age_styles() -> None:
    app = create_app()
    override_authenticated_user(app, make_authenticated_user())
    service = FakeVolunteerApplicationsService()
    now = datetime.now(UTC)
    friend_relationship = VolunteerApplicationFriendRelationship(
        relationship_id=1,
        inviter_application_id=1,
        invitee_application_id=5,
        inviter_name="Inga Inviter",
        inviter_email="inga@example.test",
        invitee_name=None,
        invitee_email="frida@example.test",
        created_at=now - timedelta(days=8),
    )
    service.volunteer_applications = [
        replace(service.volunteer_applications[0], registration_id=1, status="new", email="old@example.test", created_at=now - timedelta(days=8), friend_invitees=[friend_relationship]),
        replace(service.volunteer_applications[0], registration_id=2, status="new", email="red@example.test", created_at=now - timedelta(days=5)),
        replace(service.volunteer_applications[0], registration_id=3, status="new", email="yellow@example.test", created_at=now - timedelta(days=3)),
        replace(service.volunteer_applications[0], registration_id=4, status="contacted", email="moved@example.test", created_at=now - timedelta(days=8)),
        replace(service.volunteer_applications[0], registration_id=5, status="new", source="friend_invite", email="pending@example.test", pending_volunteer_id=None, first_name=None, last_name=None, invited_by=friend_relationship, created_at=now - timedelta(days=1)),
    ]
    app.dependency_overrides[get_volunteer_applications_service] = lambda: service
    app.dependency_overrides[get_volunteers_service] = lambda: FakeVolunteersService()
    client = TestClient(app)

    response = client.get("/volunteer-applications")

    assert response.status_code == 200
    assert response.text.count("data-application-sort") == 5
    assert response.text.count('data-sort-direction="asc"') == 2
    assert response.text.count('data-sort-direction="desc"') == 3
    assert response.text.count("Nyeste først") == 3
    assert "application-card-critical" in response.text
    assert "application-card-age-danger" in response.text
    assert "application-card-age-warning" in response.text
    assert 'datetime="' in response.text
    assert "dager gammel" in response.text
    assert "Inviterte: Venn venter på innsending" in response.text
    assert "Venter på innsending · Invitert av Inga Inviter" in response.text
    assert "pending@example.test" not in response.text
    assert "frida@example.test" not in response.text
    contacted_card = response.text.split('data-state="contacted"', 1)[1].split("</article>", 1)[0]
    assert "application-card-critical" not in contacted_card
    assert "application-card-age-danger" not in contacted_card
    assert "application-card-age-warning" not in contacted_card
    assert "dager gammel" not in contacted_card


def test_live_application_search_returns_only_board_and_passes_filters() -> None:
    app = create_app()
    override_authenticated_user(app, make_authenticated_user())
    service = FakeVolunteerApplicationsService()
    calls = []

    async def search(**filters):
        calls.append(filters)
        return []

    service.list_volunteer_applications = search
    app.dependency_overrides[get_volunteer_applications_service] = lambda: service
    client = TestClient(app)
    response = client.get(
        "/volunteer-applications?q=sample&application_status=trial&group_id=3",
        headers={"HX-Request": "true", "HX-Target": "section#volunteer-application-list-panel"},
    )

    assert response.status_code == 200
    assert calls == [{"query": "sample", "application_status": "trial", "group_id": 3, "group_ids": None}]
    assert service.recent_registration_calls == []
    assert '<html' not in response.text
    assert response.text.count('data-application-state=') == 5


def test_cancel_invitation_redirects_back_to_board() -> None:
    app = create_app()
    override_authenticated_user(app, make_authenticated_user())
    service = FakeVolunteerApplicationsService()
    calls = []

    async def search(**filters):
        calls.append(filters)
        return []

    service.list_volunteer_applications = search
    app.dependency_overrides[get_volunteer_applications_service] = lambda: service
    client = TestClient(app)
    response = client.delete(
        "/volunteer-applications/7?q=sample&group_id=3",
        headers={"HX-Request": "true"},
    )

    assert response.status_code == 200
    assert service.deleted_registration_ids == [7]
    assert calls == []
    assert response.headers["HX-Redirect"] == "/volunteer-applications"


@pytest.fixture(autouse=True)
def application_groups(monkeypatch):
    resolver = AsyncMock(return_value=None)
    monkeypatch.setattr(AdminAccountsService, "application_group_filter", resolver)
    return resolver


@pytest.mark.parametrize("association", [[3, 4], None, []])
def test_applications_default_to_user_associations(application_groups, association):
    application_groups.return_value = association
    app = create_app()
    override_authenticated_user(app, make_authenticated_user())
    service = FakeVolunteerApplicationsService()
    service.list_volunteer_applications = AsyncMock(return_value=[])
    app.dependency_overrides[get_volunteer_applications_service] = lambda: service
    response = TestClient(app).get("/volunteer-applications", headers={"HX-Target": "section#volunteer-application-list-panel"})
    assert response.status_code == 200
    application_groups.assert_awaited_once()
    if association == []:
        service.list_volunteer_applications.assert_not_awaited()
    else:
        assert service.list_volunteer_applications.call_args.kwargs["group_ids"] == association


@pytest.mark.parametrize("query, expected", [("group_ids=4", [4]), ("groups_selected=true", None)])
def test_application_group_selection_overrides_default(application_groups, query, expected):
    application_groups.return_value = [3]
    app = create_app()
    override_authenticated_user(app, make_authenticated_user())
    service = FakeVolunteerApplicationsService()
    service.list_volunteer_applications = AsyncMock(return_value=[])
    app.dependency_overrides[get_volunteer_applications_service] = lambda: service
    response = TestClient(app).get("/volunteer-applications?" + query, headers={"HX-Target": "section#volunteer-application-list-panel"})
    assert response.status_code == 200
    application_groups.assert_not_awaited()
    assert service.list_volunteer_applications.call_args.kwargs["group_ids"] == expected
