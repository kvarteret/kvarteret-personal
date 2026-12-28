from __future__ import annotations

from app.domain.volunteer_applications.models import (
    ActiveVolunteerRegistrationExistsError,
    UnavailableApplicationRoleError,
    VolunteerApplicationConflictError,
    VolunteerApplicationDetail,
    VolunteerApplicationNotFoundError,
    VolunteerApplicationsRepositoryProtocol,
    VolunteerCreatorProtocol,
)
from app.domain.volunteer_applications.queries import VolunteerApplicationsQueries
from app.domain.volunteer_applications.state_machine import (
    ApplicationState,
    IllegalTransition,
)
from app.domain.volunteer_applications.workflow import VolunteerApplicationWorkflow
from app.errors import NotConfiguredError
from app.shared.phone_numbers import (
    normalize_phone_number,
)
from app.shared.profile_completeness import missing_profile_field_labels
from app.shared.semester import get_current_semester_code

_REGISTRATION_NOT_FOUND = "Registration was not found."
_CHANGED_CONCURRENTLY = (
    "The application was changed by someone else. Reload and try again."
)


class AssignmentService(VolunteerApplicationsQueries):
    volunteer_creator: VolunteerCreatorProtocol
    workflow: VolunteerApplicationWorkflow

    def _require_repository(self) -> VolunteerApplicationsRepositoryProtocol:
        if self.repository is None:
            raise NotConfiguredError(
                "Volunteer applications require a configured repository."
            )
        return self.repository

    async def get_volunteer_application_detail(
        self, registration_id: int
    ) -> VolunteerApplicationDetail | None:
        return await self.repository.get_volunteer_application_detail(registration_id)

    async def mark_contacted(
        self,
        registration_id: int,
        *,
        actor_user_account_id: int | None = None,
    ) -> VolunteerApplicationDetail:
        try:
            return await self.workflow.contact(
                registration_id,
                actor_user_account_id=actor_user_account_id,
            )
        except IllegalTransition as exc:
            raise VolunteerApplicationConflictError(str(exc)) from exc

    async def start_trial(
        self,
        registration_id: int,
        *,
        base_url: str | None = None,
        actor_user_account_id: int | None = None,
    ) -> VolunteerApplicationDetail:
        try:
            return await self.workflow.start_trial(
                registration_id,
                base_url=base_url,
                actor_user_account_id=actor_user_account_id,
            )
        except IllegalTransition as exc:
            raise VolunteerApplicationConflictError(str(exc)) from exc

    async def reject_volunteer_application(
        self,
        registration_id: int,
        *,
        actor_user_account_id: int | None = None,
    ) -> VolunteerApplicationDetail:
        try:
            return await self.workflow.reject(
                registration_id,
                actor_user_account_id=actor_user_account_id,
            )
        except IllegalTransition as exc:
            raise VolunteerApplicationConflictError(str(exc)) from exc

    async def reopen_volunteer_application(
        self,
        registration_id: int,
        *,
        actor_user_account_id: int | None = None,
    ) -> VolunteerApplicationDetail:
        try:
            return await self.workflow.reopen(
                registration_id,
                actor_user_account_id=actor_user_account_id,
            )
        except IllegalTransition as exc:
            raise VolunteerApplicationConflictError(str(exc)) from exc

    async def restore_volunteer_application(
        self,
        registration_id: int,
        *,
        actor_user_account_id: int | None = None,
    ) -> VolunteerApplicationDetail:
        detail = await self.get_volunteer_application_detail(registration_id)
        if detail is None:
            raise VolunteerApplicationNotFoundError(_REGISTRATION_NOT_FOUND)
        if detail.promoted_volunteer_id is None or detail.promoted_at is None:
            raise VolunteerApplicationConflictError(
                "Only previously promoted applications can be restored as volunteers."
            )
        if not detail.profile_complete:
            raise VolunteerApplicationConflictError(
                _incomplete_profile_error_message(detail)
            )
        try:
            return await self.workflow.restore_volunteer(
                registration_id,
                actor_user_account_id=actor_user_account_id,
            )
        except IllegalTransition as exc:
            raise VolunteerApplicationConflictError(str(exc)) from exc

    async def set_application_status_record(
        self,
        registration_id: int,
        *,
        status: ApplicationState,
        expected_status: ApplicationState,
        start_trial: bool = False,
    ) -> VolunteerApplicationDetail:
        repository = self._require_repository()
        detail = await self.get_volunteer_application_detail(registration_id)
        if detail is None:
            raise VolunteerApplicationNotFoundError(_REGISTRATION_NOT_FOUND)
        await repository.lock_registration_emails([detail.email])
        detail = await self.get_volunteer_application_detail(registration_id)
        if detail is None:
            raise VolunteerApplicationNotFoundError(_REGISTRATION_NOT_FOUND)
        # The workflow validated the transition before the lock was held; a
        # concurrent request may have moved the application since then.
        if detail.status != expected_status:
            raise VolunteerApplicationConflictError(_CHANGED_CONCURRENTLY)
        if start_trial and detail.status != ApplicationState.CONTACTED:
            raise VolunteerApplicationConflictError(
                "Only contacted applications can start a trial."
            )
        if start_trial or (
            status == ApplicationState.CONTACTED
            and detail.status == ApplicationState.NOT_VOLUNTEER
        ):
            duplicate_registration = (
                await repository.find_active_registration_for_target(
                    detail.email,
                    group_id=detail.initial_group_id or detail.first_choice_group_id,
                    role_id=detail.initial_role_id,
                    exclude_id=registration_id,
                )
            )
            if duplicate_registration is not None:
                raise ActiveVolunteerRegistrationExistsError(
                    duplicate_registration, detail.email
                )
        if (
            status == ApplicationState.NOT_VOLUNTEER
            and detail.trial_assignment_id is not None
            and detail.promoted_volunteer_id is not None
        ):
            await self.volunteer_creator.remove_trial_assignment(
                volunteer_id=detail.promoted_volunteer_id,
                assignment_id=detail.trial_assignment_id,
            )
        trial_volunteer_id = detail.promoted_volunteer_id
        trial_assignment_id = detail.trial_assignment_id
        owns_profile = detail.owns_volunteer_profile
        if start_trial and trial_assignment_id is None:
            resolved_group_id = detail.initial_group_id or detail.first_choice_group_id
            if (
                resolved_group_id is not None
                and detail.initial_role_id is not None
                and not await repository.role_matches_group(
                    role_id=detail.initial_role_id, group_id=resolved_group_id
                )
            ):
                raise UnavailableApplicationRoleError(resolved_group_id, detail.initial_role_id)
            trial_volunteer_id = (
                trial_volunteer_id
                or await repository.find_volunteer_id_by_email(detail.email)
            )
            if trial_volunteer_id is not None:
                (
                    trial_volunteer_id,
                    trial_assignment_id,
                ) = await self.volunteer_creator.add_application_assignment(
                    volunteer_id=trial_volunteer_id,
                    group_id=resolved_group_id,
                    role_id=detail.initial_role_id,
                    semester_code=get_current_semester_code(),
                    contract_signed=False,
                )
            else:
                await self._reject_phone_duplicate(detail)
                owns_profile = True
                (
                    trial_volunteer_id,
                    trial_assignment_id,
                ) = await self.volunteer_creator.create_from_application(
                    first_name=detail.first_name,
                    last_name=detail.last_name or detail.email,
                    email=detail.email,
                    gender=detail.gender or "A",
                    birth_date=detail.birth_date,
                    street_address=detail.address,
                    postal_code=detail.postal_code,
                    phone=normalize_phone_number(detail.phone),
                    photo_sha1=detail.photo_sha1,
                    photo_filetype=detail.photo_filetype,
                    group_id=resolved_group_id,
                    role_id=detail.initial_role_id,
                    semester_code=get_current_semester_code(),
                    contract_signed=False,
                )
        updated = await repository.set_application_status(
            registration_id,
            status=status,
            start_trial=start_trial,
            volunteer_id=trial_volunteer_id if start_trial else None,
            trial_assignment_id=trial_assignment_id if start_trial else None,
            owns_volunteer_profile=owns_profile if start_trial else None,
            expected_status=expected_status,
        )
        if not updated:
            raise VolunteerApplicationConflictError(_CHANGED_CONCURRENTLY)
        refreshed = await self.get_volunteer_application_detail(registration_id)
        if refreshed is None:
            raise VolunteerApplicationNotFoundError(_REGISTRATION_NOT_FOUND)
        return refreshed

    async def _reject_phone_duplicate(self, detail) -> None:
        # Same phone but a different email is how a typo'd signup becomes a second
        # profile. shortcut: blocks shared phones too; admin fixes the profile email.
        ids = await self._require_repository().find_volunteer_ids_by_phone(detail.phone)
        if ids:
            raise VolunteerApplicationConflictError(
                f"Telefonnummeret tilhører allerede frivillig #{ids[0]}. "
                "Oppdater e-posten på den profilen slik at den matcher søknaden."
            )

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
        try:
            return await self.workflow.approve(
                registration_id,
                accepted_group_id=accepted_group_id,
                accepted_role_id=accepted_role_id,
                assignment_year=assignment_year,
                assignment_term=assignment_term,
                contract_signed=contract_signed,
                base_url=base_url,
                actor_user_account_id=actor_user_account_id,
            )
        except IllegalTransition as exc:
            raise VolunteerApplicationConflictError(str(exc)) from exc

    async def approve_application_record(
        self,
        registration_id: int,
        *,
        accepted_group_id: int | None = None,
        accepted_role_id: int | None = None,
        assignment_year: int | None = None,
        assignment_term: int | None = None,
        contract_signed: bool = True,
    ) -> tuple[VolunteerApplicationDetail, int]:
        repository = self._require_repository()
        detail = await self.get_volunteer_application_detail(registration_id)
        if detail is None:
            raise VolunteerApplicationNotFoundError(_REGISTRATION_NOT_FOUND)
        await repository.lock_registration_emails([detail.email])
        detail = await self.get_volunteer_application_detail(registration_id)
        if detail is None:
            raise VolunteerApplicationNotFoundError(_REGISTRATION_NOT_FOUND)
        if detail.status != ApplicationState.TRIAL:
            raise VolunteerApplicationConflictError(
                "Only trial applications can be promoted."
            )
        if not detail.profile_complete:
            raise VolunteerApplicationConflictError(
                _incomplete_profile_error_message(detail)
            )
        resolved_group_id = (
            accepted_group_id or detail.initial_group_id or detail.first_choice_group_id
        )
        allowed_group_ids = {
            group_id
            for group_id in [
                detail.initial_group_id,
                detail.first_choice_group_id,
            ]
            if group_id is not None
        }
        if resolved_group_id is None:
            raise VolunteerApplicationConflictError(
                "Choose a group before promoting this prospect."
            )
        if allowed_group_ids and resolved_group_id not in allowed_group_ids:
            raise VolunteerApplicationConflictError(
                "The chosen group is not one of the registered committee choices."
            )
        resolved_role_id = accepted_role_id or detail.initial_role_id
        if resolved_role_id is None:
            raise VolunteerApplicationConflictError(
                "Choose a role before promoting this prospect."
            )
        if not (
            await repository.role_matches_group(
                role_id=resolved_role_id, group_id=resolved_group_id
            )
        ):
            raise UnavailableApplicationRoleError(resolved_group_id, resolved_role_id)
        if assignment_year is not None and not 1900 <= assignment_year <= 3000:
            raise VolunteerApplicationConflictError(
                "Year must be between 1900 and 3000."
            )
        if assignment_term is not None and assignment_term not in {1, 2}:
            raise VolunteerApplicationConflictError("Choose a valid semester.")
        if (assignment_year is None) != (assignment_term is None):
            raise VolunteerApplicationConflictError("Choose both year and semester.")
        semester_code = (
            assignment_year * 10 + assignment_term
            if assignment_year is not None and assignment_term is not None
            else get_current_semester_code()
        )
        # The volunteers module owns onboarding; this module only flips
        # its own invite row once the owning service reports the new id.
        linked_id = (
            detail.promoted_volunteer_id
            or await repository.find_volunteer_id_by_email(detail.email)
        )
        # A submission may be stale or incomplete even when marked submitted.
        # Never replay it over a complete canonical profile.
        if linked_id is not None and (
            not detail.owns_volunteer_profile or detail.linked_profile_complete
        ):
            volunteer_id, _ = await self.volunteer_creator.add_application_assignment(
                volunteer_id=linked_id,
                group_id=resolved_group_id,
                role_id=resolved_role_id,
                semester_code=semester_code,
                contract_signed=contract_signed,
                assignment_id=detail.trial_assignment_id,
            )
        else:
            if linked_id is None:
                await self._reject_phone_duplicate(detail)
            volunteer_id, _ = await self.volunteer_creator.create_from_application(
                first_name=detail.first_name,
                last_name=detail.last_name or "",
                email=detail.email,
                gender=detail.gender or "A",
                birth_date=detail.birth_date,
                street_address=detail.address,
                postal_code=detail.postal_code,
                phone=normalize_phone_number(detail.phone),
                photo_sha1=detail.photo_sha1,
                photo_filetype=detail.photo_filetype,
                group_id=resolved_group_id,
                role_id=resolved_role_id,
                semester_code=semester_code,
                contract_signed=contract_signed,
                volunteer_id=linked_id,
                assignment_id=detail.trial_assignment_id,
            )
        await repository.mark_promoted(
            registration_id=detail.registration_id,
            volunteer_id=volunteer_id,
            accepted_group_id=resolved_group_id,
        )
        return detail, volunteer_id


def _incomplete_profile_error_message(detail: VolunteerApplicationDetail) -> str:
    labels = missing_profile_field_labels(
        tuple(getattr(detail, "missing_profile_fields", ())),
        locale="en",
    )
    suffix = f" Missing: {', '.join(labels)}." if labels else ""
    return f"The applicant must complete the full profile before promotion.{suffix}"
