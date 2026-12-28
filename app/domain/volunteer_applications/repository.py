from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sqlalchemy import (
    BigInteger,
    cast,
    delete,
    exists,
    func,
    insert,
    select,
    update,
)

from app.domain.admin_accounts.tables import user_accounts
from app.domain.audit.tables import domain_events
from app.domain.groups.tables import groups
from app.domain.role_assignments.tables import assignment_roles
from app.domain.volunteer_applications.invitation_repository import InvitationRepository
from app.domain.volunteer_applications.models import (
    PublicProspectRegistrationResult,
    TrialApplicantCardSnapshot,
    VolunteerApplicationDetail,
    VolunteerApplicationFriendInvite,
    VolunteerApplicationStatusEvent,
    VolunteerApplicationSubmissionInput,
)
from app.domain.volunteer_applications.state_machine import (
    ApplicationState,
    DomainEventRecord,
)
from app.domain.volunteer_applications.tables import (
    volunteer_application_friend_invitations,
    volunteer_application_invites,
    volunteer_application_submissions,
    volunteer_prospect_submissions,
)
from app.domain.volunteers.tables import volunteer_photos, volunteer_records
from app.media_tokens import MediaTokenService
from app.observability import current_trace_id
from app.shared.phone_numbers import normalize_phone_number
from app.shared.profile_completeness import (
    has_profile_photo,
    missing_required_profile_fields,
)


class VolunteerApplicationsRepository(InvitationRepository):
    def __init__(self, media_token_service: MediaTokenService | None = None) -> None:
        self.media_token_service = media_token_service

    async def create_public_prospect_registration(
        self,
        *,
        token: str,
        email: str,
        first_name: str | None,
        last_name: str,
        phone: str | None,
        study_institution: str | None,
        background_details: str | None,
        first_choice_label: str,
        second_choice_label: str | None,
        initial_group_id: int | None,
        initial_role_id: int | None,
        first_choice_group_id: int,
        second_choice_group_id: int | None,
        friend_invites: list[tuple[str, str]] | None = None,
        inviter_name: str | None = None,
        origin_trace_id: str | None = None,
    ) -> PublicProspectRegistrationResult:
        friend_invites = friend_invites or []
        created_friend_invites: list[VolunteerApplicationFriendInvite] = []
        session = self.session
        inserted = (
            (
                await session.execute(
                    insert(volunteer_application_invites)
                    .values(
                        token=token,
                        email=email,
                        source="public_signup",
                        status=ApplicationState.NEW,
                        initial_group_id=initial_group_id,
                        initial_role_id=initial_role_id,
                        first_choice_group_id=first_choice_group_id,
                        second_choice_group_id=second_choice_group_id,
                        first_choice_label=first_choice_label,
                        second_choice_label=second_choice_label,
                        trial_shift_attended=False,
                        origin_trace_id=origin_trace_id,
                    )
                    .returning(volunteer_application_invites.c.id)
                )
            )
            .mappings()
            .one()
        )
        await session.execute(
            insert(volunteer_application_submissions).values(
                invite_id=inserted["id"],
                first_name=first_name,
                last_name=last_name,
                email=email,
                phone=normalize_phone_number(phone),
                gender="A",
                studiested=study_institution,
                bakgrunn=background_details,
            )
        )
        for friend_email, friend_token in friend_invites:
            existing_friend = await self.find_active_registration_for_target(
                friend_email,
                group_id=first_choice_group_id,
                role_id=initial_role_id,
            )
            if existing_friend is not None:
                # Repeated invitations must not overwrite or leak a private application.
                continue
            friend_row = (
                (
                    await session.execute(
                        insert(volunteer_application_invites)
                        .values(
                            token=friend_token,
                            email=friend_email,
                            source="friend_invite",
                            status=ApplicationState.NEW,
                            initial_group_id=initial_group_id,
                            initial_role_id=initial_role_id,
                            first_choice_group_id=first_choice_group_id,
                            second_choice_group_id=second_choice_group_id,
                            first_choice_label=first_choice_label,
                            second_choice_label=second_choice_label,
                            trial_shift_attended=False,
                            origin_trace_id=origin_trace_id,
                        )
                        .returning(
                            volunteer_application_invites.c.id,
                            volunteer_application_invites.c.token,
                            volunteer_application_invites.c.email,
                        )
                    )
                )
                .mappings()
                .one()
            )
            await session.execute(
                insert(volunteer_application_friend_invitations).values(
                    inviter_application_id=inserted["id"],
                    invitee_application_id=friend_row["id"],
                    inviter_name_snapshot=inviter_name,
                    inviter_email_snapshot=email,
                    invitee_email_snapshot=friend_row["email"],
                    created_at=func.now(),
                )
            )
            created_friend_invites.append(
                VolunteerApplicationFriendInvite(
                    registration_id=friend_row["id"],
                    token=friend_row["token"],
                    email=friend_row["email"],
                    inviter_name=inviter_name or email,
                )
            )
        detail = await self.get_volunteer_application_detail(inserted["id"])
        assert detail is not None
        return PublicProspectRegistrationResult(
            detail=detail, friend_invites=created_friend_invites
        )

    async def count_pending_volunteer_applications(self) -> int:
        stmt = (
            select(func.count())
            .select_from(
                volunteer_application_invites.join(
                    volunteer_application_submissions,
                    volunteer_application_submissions.c.invite_id
                    == volunteer_application_invites.c.id,
                )
            )
            .where(
                volunteer_application_invites.c.status.not_in(
                    [ApplicationState.VOLUNTEER, ApplicationState.NOT_VOLUNTEER]
                )
            )
        )
        session = self.session
        count = await session.scalar(stmt)
        return int(count or 0)

    async def get_volunteer_application_detail(
        self, registration_id: int
    ) -> VolunteerApplicationDetail | None:
        return await self._get_detail(
            select(volunteer_application_invites.c.id).where(
                volunteer_application_invites.c.id == registration_id
            )
        )

    async def get_volunteer_application_by_token(
        self, token: str
    ) -> VolunteerApplicationDetail | None:
        return await self._get_detail(
            select(volunteer_application_invites.c.id).where(
                volunteer_application_invites.c.token == token
            )
        )

    async def save_submission(
        self,
        *,
        registration_id: int,
        email: str,
        submission: VolunteerApplicationSubmissionInput,
        photo_sha1: str | None,
        photo_filetype: str | None,
    ) -> None:
        session = self.session
        registration_row = (
            (
                await session.execute(
                    select(
                        volunteer_application_invites.c.promoted_volunteer_id,
                        volunteer_application_invites.c.owns_volunteer_profile,
                    )
                    .where(volunteer_application_invites.c.id == registration_id)
                    .limit(1)
                )
            )
            .mappings()
            .first()
        )
        if registration_row is None:
            return

        volunteer_id = registration_row["promoted_volunteer_id"]
        if volunteer_id is not None and registration_row["owns_volunteer_profile"]:
            await session.execute(
                update(volunteer_records)
                .where(volunteer_records.c.id == volunteer_id)
                .values(
                    first_name=submission.first_name,
                    last_name=submission.last_name,
                    email=email,
                    gender=submission.gender,
                    birth_date=submission.birth_date,
                    street_address=submission.address,
                    postal_code=submission.postal_code,
                    phone=normalize_phone_number(submission.phone),
                )
            )
            if photo_sha1 and photo_filetype:
                existing_photo = (
                    (
                        await session.execute(
                            select(volunteer_photos.c.volunteer_id)
                            .where(volunteer_photos.c.volunteer_id == volunteer_id)
                            .limit(1)
                        )
                    )
                    .mappings()
                    .first()
                )
                if existing_photo:
                    await session.execute(
                        update(volunteer_photos)
                        .where(volunteer_photos.c.volunteer_id == volunteer_id)
                        .values(sha1=photo_sha1, filetype=photo_filetype)
                    )
                else:
                    await session.execute(
                        insert(volunteer_photos).values(
                            volunteer_id=volunteer_id,
                            sha1=photo_sha1,
                            filetype=photo_filetype,
                        )
                    )

        existing_row = (
            (
                await session.execute(
                    select(
                        volunteer_application_submissions.c.id,
                        volunteer_application_submissions.c.studiested,
                        volunteer_application_submissions.c.bakgrunn,
                    )
                    .where(
                        volunteer_application_submissions.c.invite_id == registration_id
                    )
                    .limit(1)
                )
            )
            .mappings()
            .first()
        )
        payload = {
            "first_name": submission.first_name,
            "last_name": submission.last_name,
            "email": email,
            "gender": submission.gender,
            "birth_date": submission.birth_date,
            "street_address": submission.address,
            "postal_code": submission.postal_code,
            "phone": normalize_phone_number(submission.phone),
            "photo_sha1": photo_sha1,
            "photo_filetype": photo_filetype,
            "studiested": existing_row["studiested"] if existing_row else None,
            "bakgrunn": existing_row["bakgrunn"] if existing_row else None,
        }
        if existing_row:
            await session.execute(
                update(volunteer_application_submissions)
                .where(volunteer_application_submissions.c.invite_id == registration_id)
                .values(**payload)
            )
        else:
            await session.execute(
                insert(volunteer_application_submissions).values(
                    invite_id=registration_id,
                    **payload,
                )
            )
        await session.execute(
            update(volunteer_application_invites)
            .where(volunteer_application_invites.c.id == registration_id)
            .values(full_profile_submitted_at=func.now())
        )

    async def set_application_status(
        self,
        registration_id: int,
        *,
        status: ApplicationState,
        start_trial: bool = False,
        volunteer_id: int | None = None,
        trial_assignment_id: int | None = None,
        owns_volunteer_profile: bool | None = None,
        expected_status: ApplicationState | None = None,
    ) -> bool:
        """Write the new status; return False if ``expected_status`` no longer holds."""
        values: dict[str, object] = {"status": status}
        if owns_volunteer_profile is not None:
            values["owns_volunteer_profile"] = owns_volunteer_profile
        if status == ApplicationState.NOT_VOLUNTEER:
            values["trial_assignment_id"] = None
        if volunteer_id is not None:
            values["promoted_volunteer_id"] = volunteer_id
        if start_trial:
            started_at = datetime.now(UTC)
            values.update(
                trial_assignment_id=trial_assignment_id,
                trial_started_at=started_at,
                trial_ends_at=started_at + timedelta(days=30),
            )
        stmt = (
            update(volunteer_application_invites)
            .where(volunteer_application_invites.c.id == registration_id)
            .values(**values)
        )
        if expected_status is not None:
            # Compare-and-set: a concurrent transition makes this a no-op.
            stmt = stmt.where(volunteer_application_invites.c.status == expected_status)
        result = await self.session.execute(stmt)
        return result.rowcount == 1

    async def photo_in_use(self, sha1: str) -> bool:
        return bool(
            await self.session.scalar(
                select(
                    exists().where(volunteer_photos.c.sha1 == sha1)
                    | exists().where(
                        volunteer_application_submissions.c.photo_sha1 == sha1
                    )
                )
            )
        )

    async def mark_promoted(
        self,
        *,
        registration_id: int,
        volunteer_id: int,
        accepted_group_id: int,
    ) -> None:
        await self.execute(
            update(volunteer_application_invites)
            .where(volunteer_application_invites.c.id == registration_id)
            .values(
                promoted_volunteer_id=volunteer_id,
                promoted_at=func.now(),
                status=ApplicationState.VOLUNTEER,
                initial_group_id=accepted_group_id,
            )
        )

    async def find_active_trial_applicant_by_email(
        self, email: str, *, include_expired: bool = False
    ) -> TrialApplicantCardSnapshot | None:
        return await self._find_active_trial_applicant(
            email=email, include_expired=include_expired
        )

    async def get_active_trial_applicant(
        self, application_id: int, *, include_expired: bool = False
    ) -> TrialApplicantCardSnapshot | None:
        return await self._find_active_trial_applicant(
            application_id=application_id, include_expired=include_expired
        )

    async def _find_active_trial_applicant(
        self,
        *,
        email: str | None = None,
        application_id: int | None = None,
        include_expired: bool = False,
    ) -> TrialApplicantCardSnapshot | None:
        accepted_group = groups.alias("trial_group")
        accepted_role = assignment_roles.alias("trial_role")
        stmt = (
            select(
                volunteer_application_invites.c.id,
                volunteer_application_invites.c.promoted_volunteer_id,
                volunteer_application_invites.c.created_at,
                volunteer_application_invites.c.trial_ends_at,
                func.coalesce(
                    volunteer_records.c.first_name,
                    volunteer_application_submissions.c.first_name,
                ).label("first_name"),
                func.coalesce(
                    volunteer_records.c.last_name,
                    volunteer_application_submissions.c.last_name,
                ).label("last_name"),
                volunteer_records.c.birth_date.label("linked_birth_date"),
                volunteer_application_submissions.c.birth_date,
                func.coalesce(
                    volunteer_photos.c.sha1,
                    volunteer_application_submissions.c.photo_sha1,
                ).label("photo_sha1"),
                func.coalesce(
                    volunteer_photos.c.filetype,
                    volunteer_application_submissions.c.photo_filetype,
                ).label("photo_filetype"),
                accepted_group.c.name.label("group_name"),
                accepted_group.c.discount_tier,
                accepted_role.c.name.label("role_name"),
            )
            .select_from(
                volunteer_application_invites.outerjoin(
                    volunteer_application_submissions,
                    volunteer_application_submissions.c.invite_id
                    == volunteer_application_invites.c.id,
                )
                .outerjoin(
                    volunteer_records,
                    volunteer_records.c.id
                    == volunteer_application_invites.c.promoted_volunteer_id,
                )
                .outerjoin(
                    volunteer_photos,
                    volunteer_photos.c.volunteer_id == volunteer_records.c.id,
                )
                .outerjoin(
                    accepted_group,
                    accepted_group.c.id
                    == func.coalesce(
                        volunteer_application_invites.c.initial_group_id,
                        volunteer_application_invites.c.first_choice_group_id,
                    ),
                )
                .outerjoin(
                    accepted_role,
                    accepted_role.c.id
                    == volunteer_application_invites.c.initial_role_id,
                )
            )
            .where(
                volunteer_application_invites.c.status == ApplicationState.TRIAL,
                volunteer_application_invites.c.trial_ends_at.is_not(None),
            )
            .order_by(
                volunteer_application_invites.c.trial_ends_at.desc(),
                volunteer_application_invites.c.id.asc(),
            )
            .limit(1)
        )
        if not include_expired:
            stmt = stmt.where(volunteer_application_invites.c.trial_ends_at > func.now())
        if email is not None:
            stmt = stmt.where(
                func.lower(volunteer_application_invites.c.email) == email.lower()
            )
        if application_id is not None:
            stmt = stmt.where(volunteer_application_invites.c.id == application_id)
        row = await self.fetch_first_mapping(stmt)
        if row is None:
            return None
        return TrialApplicantCardSnapshot(
            application_id=row["id"],
            volunteer_id=row["promoted_volunteer_id"],
            first_name=row["first_name"] or "",
            last_name=row["last_name"] or "",
            birth_date=row["linked_birth_date"]
            or (
                row["birth_date"].date()
                if isinstance(row["birth_date"], datetime)
                else row["birth_date"]
            ),
            created_at=row["created_at"],
            trial_ends_at=row["trial_ends_at"],
            photo_path=(
                f"{row['photo_sha1']}.{row['photo_filetype']}"
                if row["photo_sha1"] and row["photo_filetype"]
                else None
            ),
            group_name=row["group_name"] or "Kvarteret",
            role_name=row["role_name"] or "Prøvefrivillig",
            discount_level=row["discount_tier"],
        )

    async def delete_volunteer_application(self, registration_id: int) -> None:
        session = self.session
        array_function = (
            func.json_array_elements_text
            if session.get_bind().dialect.name == "postgresql"
            else func.json_each
        )
        batch = array_function(
            volunteer_prospect_submissions.c.registration_ids
        ).table_valued("value")
        # The secondary application is not covered by the primary-ID foreign key.
        await session.execute(
            delete(volunteer_prospect_submissions).where(
                (volunteer_prospect_submissions.c.registration_id == registration_id)
                | select(1)
                .select_from(batch)
                .where(cast(batch.c.value, BigInteger) == registration_id)
                .exists()
            )
        )
        await session.execute(
            delete(volunteer_application_submissions).where(
                volunteer_application_submissions.c.invite_id == registration_id
            )
        )
        await session.execute(
            delete(volunteer_application_invites).where(
                volunteer_application_invites.c.id == registration_id
            )
        )

    async def append_domain_event(
        self, event: DomainEventRecord, *, subject_id: int
    ) -> int:
        """Append one audit row; runs in the ambient request transaction
        so the event commits or rolls back with the state change it records."""
        result = await self.session.execute(
            insert(domain_events)
            .values(
                event_type=event.event_type,
                actor_user_account_id=event.actor_user_account_id,
                subject_type=event.subject_type,
                subject_id=subject_id,
                payload=event.payload,
                occurred_at=event.occurred_at,
                trace_id=event.trace_id or current_trace_id(),
            )
            .returning(domain_events.c.id)
        )
        return int(result.scalar_one())

    async def _get_detail(self, id_query) -> VolunteerApplicationDetail | None:
        accepted_group = groups.alias("accepted_group")
        first_choice_group = groups.alias("first_choice_group")
        second_choice_group = groups.alias("second_choice_group")
        accepted_role = assignment_roles.alias("accepted_role")
        detail_stmt = (
            select(
                volunteer_application_invites.c.id,
                volunteer_application_invites.c.token,
                volunteer_application_invites.c.email,
                volunteer_application_invites.c.created_at,
                volunteer_application_invites.c.source,
                volunteer_application_invites.c.status,
                volunteer_application_invites.c.initial_group_id,
                volunteer_application_invites.c.initial_role_id,
                volunteer_application_invites.c.first_choice_group_id,
                volunteer_application_invites.c.second_choice_group_id,
                volunteer_application_invites.c.trial_shift_attended,
                volunteer_application_invites.c.trial_shift_marked_at,
                volunteer_application_invites.c.trial_started_at,
                volunteer_application_invites.c.trial_ends_at,
                volunteer_application_invites.c.full_profile_submitted_at,
                volunteer_application_invites.c.promoted_volunteer_id,
                volunteer_application_invites.c.promoted_at,
                volunteer_application_invites.c.trial_assignment_id,
                volunteer_application_invites.c.owns_volunteer_profile,
                volunteer_application_invites.c.origin_trace_id,
                volunteer_application_submissions.c.id.label("pending_volunteer_id"),
                volunteer_application_submissions.c.first_name,
                volunteer_application_submissions.c.last_name,
                volunteer_application_submissions.c.phone,
                volunteer_application_submissions.c.birth_date,
                volunteer_application_submissions.c.gender,
                volunteer_application_submissions.c.street_address,
                volunteer_application_submissions.c.postal_code,
                volunteer_application_submissions.c.photo_sha1,
                volunteer_application_submissions.c.photo_filetype,
                volunteer_application_submissions.c.studiested,
                volunteer_application_submissions.c.bakgrunn,
                volunteer_records.c.id.label("linked_volunteer_id"),
                volunteer_records.c.last_name.label("linked_last_name"),
                volunteer_records.c.phone.label("linked_phone"),
                volunteer_records.c.birth_date.label("linked_birth_date"),
                volunteer_records.c.street_address.label("linked_street_address"),
                volunteer_records.c.postal_code.label("linked_postal_code"),
                volunteer_photos.c.sha1.label("linked_photo_sha1"),
                volunteer_photos.c.filetype.label("linked_photo_filetype"),
                accepted_group.c.name.label("initial_group_name"),
                accepted_role.c.name.label("initial_role_name"),
                func.coalesce(
                    volunteer_application_invites.c.first_choice_label,
                    first_choice_group.c.name,
                ).label("first_choice_group_name"),
                func.coalesce(
                    volunteer_application_invites.c.second_choice_label,
                    second_choice_group.c.name,
                ).label("second_choice_group_name"),
            )
            .select_from(
                volunteer_application_invites.outerjoin(
                    volunteer_application_submissions,
                    volunteer_application_submissions.c.invite_id
                    == volunteer_application_invites.c.id,
                )
                .outerjoin(
                    volunteer_records,
                    volunteer_records.c.id
                    == volunteer_application_invites.c.promoted_volunteer_id,
                )
                .outerjoin(
                    volunteer_photos,
                    volunteer_photos.c.volunteer_id == volunteer_records.c.id,
                )
                .outerjoin(
                    accepted_group,
                    accepted_group.c.id
                    == volunteer_application_invites.c.initial_group_id,
                )
                .outerjoin(
                    accepted_role,
                    accepted_role.c.id
                    == volunteer_application_invites.c.initial_role_id,
                )
                .outerjoin(
                    first_choice_group,
                    first_choice_group.c.id
                    == volunteer_application_invites.c.first_choice_group_id,
                )
                .outerjoin(
                    second_choice_group,
                    second_choice_group.c.id
                    == volunteer_application_invites.c.second_choice_group_id,
                )
            )
            .where(volunteer_application_invites.c.id.in_(id_query))
            .limit(1)
        )
        session = self.session
        row = (await session.execute(detail_stmt)).mappings().first()
        if row is None:
            return None
        invited_by = await self.get_friend_inviter(row["id"])
        friend_invitees = await self.list_friend_invitees(row["id"])
        status_history = await self.list_status_history(row["id"])
        linked_profile_missing_fields: tuple[str, ...] | None = None
        if row["linked_volunteer_id"] is not None:
            linked_profile_missing_fields = missing_required_profile_fields(
                last_name=row["linked_last_name"],
                phone=row["linked_phone"],
                birth_date=row["linked_birth_date"],
                address=row["linked_street_address"],
                postal_code=row["linked_postal_code"],
                has_photo=has_profile_photo(
                    row["linked_photo_sha1"], row["linked_photo_filetype"]
                ),
            )
        return VolunteerApplicationDetail(
            registration_id=row["id"],
            token=row["token"],
            email=row["email"],
            created_at=row["created_at"],
            submitted=row["full_profile_submitted_at"] is not None,
            source=row["source"],
            status=row["status"],
            pending_volunteer_id=row["pending_volunteer_id"],
            first_name=row["first_name"],
            last_name=row["last_name"],
            phone=row["phone"],
            birth_date=row["birth_date"],
            gender=row["gender"],
            address=row["street_address"],
            postal_code=row["postal_code"],
            photo_sha1=row["photo_sha1"],
            photo_filetype=row["photo_filetype"],
            photo_url=(
                self.media_token_service.build_photo_media_url(
                    f"{row['photo_sha1']}.{row['photo_filetype']}"
                )
                if row["photo_sha1"]
                and row["photo_filetype"]
                and self.media_token_service is not None
                else None
            ),
            study_institution=row["studiested"],
            background_details=row["bakgrunn"],
            initial_group_id=row["initial_group_id"],
            initial_group_name=row["initial_group_name"],
            initial_role_id=row["initial_role_id"],
            initial_role_name=row["initial_role_name"],
            first_choice_group_id=row["first_choice_group_id"],
            first_choice_group_name=row["first_choice_group_name"],
            second_choice_group_id=row["second_choice_group_id"],
            second_choice_group_name=row["second_choice_group_name"],
            trial_shift_attended=bool(row["trial_shift_attended"]),
            trial_shift_marked_at=row["trial_shift_marked_at"],
            trial_started_at=row["trial_started_at"],
            trial_ends_at=row["trial_ends_at"],
            promoted_volunteer_id=row["promoted_volunteer_id"],
            promoted_at=row["promoted_at"],
            trial_assignment_id=row["trial_assignment_id"],
            owns_volunteer_profile=row["owns_volunteer_profile"],
            linked_profile_missing_fields=linked_profile_missing_fields,
            invited_by=invited_by,
            friend_invitees=friend_invitees,
            status_history=status_history,
            origin_trace_id=row["origin_trace_id"],
        )

    async def list_status_history(
        self, registration_id: int
    ) -> list[VolunteerApplicationStatusEvent]:
        event_statuses = {
            "prospect_registered": ApplicationState.NEW.value,
            "application_invited": ApplicationState.NEW.value,
            "application_contacted": ApplicationState.CONTACTED.value,
            "trial_started": ApplicationState.TRIAL.value,
            "application_approved": ApplicationState.VOLUNTEER.value,
            "application_rejected": ApplicationState.NOT_VOLUNTEER.value,
            "application_reopened": ApplicationState.CONTACTED.value,
            "application_volunteer_restored": ApplicationState.VOLUNTEER.value,
        }
        actor = user_accounts.alias("event_actor")
        rows = await self.fetch_all_mappings(
            select(
                domain_events.c.event_type,
                domain_events.c.actor_user_account_id,
                domain_events.c.occurred_at,
                actor.c.display_name,
                actor.c.username,
            )
            .select_from(
                domain_events.outerjoin(
                    actor, actor.c.id == domain_events.c.actor_user_account_id
                )
            )
            .where(
                domain_events.c.subject_type == "application",
                domain_events.c.subject_id == registration_id,
                domain_events.c.event_type.in_(tuple(event_statuses)),
            )
            .order_by(domain_events.c.occurred_at.desc(), domain_events.c.id.desc())
        )
        return [
            VolunteerApplicationStatusEvent(
                event_type=row["event_type"],
                status=event_statuses[row["event_type"]],
                actor_display_name=row["display_name"] or row["username"],
                actor_user_account_id=row["actor_user_account_id"],
                occurred_at=row["occurred_at"],
            )
            for row in rows
        ]
