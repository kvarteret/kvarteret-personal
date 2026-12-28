from __future__ import annotations

from datetime import datetime
from uuid import UUID

from sqlalchemy import (
    func,
    insert,
    or_,
    select,
    update,
)
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.repository import SqlAlchemyRepository
from app.domain.admin_accounts.tables import group_admin_memberships, user_accounts
from app.domain.groups.tables import groups
from app.domain.role_assignments.tables import assignment_roles, role_assignments
from app.domain.volunteer_applications.models import (
    PublicProspectGroup,
    PublicProspectRequestClaim,
    UnavailableApplicationRoleError,
    VolunteerApplicationFriendRelationship,
    VolunteerApplicationInvite,
    VolunteerProspectIdempotencyConflictError,
)
from app.domain.volunteer_applications.state_machine import (
    ApplicationState,
)
from app.domain.volunteer_applications.tables import (
    volunteer_application_friend_invitations,
    volunteer_application_invites,
    volunteer_application_submissions,
    volunteer_prospect_idempotency_keys,
    volunteer_prospect_submissions,
)
from app.domain.volunteers.tables import volunteer_records
from app.shared.phone_numbers import normalize_phone_number


class InvitationRepository(SqlAlchemyRepository):
    async def claim_public_prospect_request(
        self,
        *,
        idempotency_key: UUID,
        request_hash: str,
        now: datetime,
    ) -> PublicProspectRequestClaim:
        existing_hash = await self.session.scalar(
            select(volunteer_prospect_idempotency_keys.c.request_hash).where(
                volunteer_prospect_idempotency_keys.c.idempotency_key == idempotency_key
            )
        )
        if existing_hash is None:
            try:
                async with self.session.begin_nested():
                    await self.session.execute(
                        insert(volunteer_prospect_idempotency_keys).values(
                            idempotency_key=idempotency_key,
                            request_hash=request_hash,
                            created_at=now,
                        )
                    )
            except IntegrityError:
                pass
            existing_hash = await self.session.scalar(
                select(volunteer_prospect_idempotency_keys.c.request_hash).where(
                    volunteer_prospect_idempotency_keys.c.idempotency_key
                    == idempotency_key
                )
            )
        if existing_hash != request_hash:
            raise VolunteerProspectIdempotencyConflictError(
                "Idempotency key was already used with different request content."
            )

        existing_submission = (
            (
                await self.session.execute(
                    select(
                        volunteer_prospect_submissions.c.status,
                        volunteer_prospect_submissions.c.registration_id,
                        volunteer_prospect_submissions.c.registration_ids,
                    ).where(
                        volunteer_prospect_submissions.c.request_hash == request_hash
                    )
                )
            )
            .mappings()
            .first()
        )
        if existing_submission is None:
            try:
                async with self.session.begin_nested():
                    await self.session.execute(
                        insert(volunteer_prospect_submissions).values(
                            request_hash=request_hash,
                            status="processing",
                            registration_id=None,
                            created_at=now,
                            updated_at=now,
                        )
                    )
                return PublicProspectRequestClaim(created=True)
            except IntegrityError:
                existing_submission = (
                    (
                        await self.session.execute(
                            select(
                                volunteer_prospect_submissions.c.status,
                                volunteer_prospect_submissions.c.registration_id,
                                volunteer_prospect_submissions.c.registration_ids,
                            ).where(
                                volunteer_prospect_submissions.c.request_hash
                                == request_hash
                            )
                        )
                    )
                    .mappings()
                    .first()
                )

        if (
            existing_submission is None
            or existing_submission["status"] != "completed"
            or existing_submission["registration_id"] is None
        ):
            raise RuntimeError("Volunteer prospect idempotency state is incomplete.")
        return PublicProspectRequestClaim(
            created=False,
            registration_id=int(existing_submission["registration_id"]),
            registration_ids=tuple(
                existing_submission["registration_ids"]
                or [existing_submission["registration_id"]]
            ),
        )

    async def complete_public_prospect_request(
        self,
        *,
        request_hash: str,
        registration_id: int,
        now: datetime,
        registration_ids: tuple[int, ...] = (),
    ) -> None:
        result = await self.session.execute(
            update(volunteer_prospect_submissions)
            .where(
                volunteer_prospect_submissions.c.request_hash == request_hash,
                volunteer_prospect_submissions.c.status == "processing",
            )
            .values(
                status="completed",
                registration_id=registration_id,
                registration_ids=list(registration_ids or (registration_id,)),
                updated_at=now,
            )
        )
        if result.rowcount != 1:
            raise RuntimeError("Volunteer prospect idempotency claim was lost.")

    async def create_volunteer_application_invitation(
        self,
        *,
        email: str,
        token: str,
        initial_group_id: int | None = None,
        initial_role_id: int | None = None,
    ) -> VolunteerApplicationInvite:
        if initial_role_id is not None and (
            initial_group_id is None
            or not await self.role_matches_group(group_id=initial_group_id, role_id=initial_role_id)
        ):
            raise UnavailableApplicationRoleError(initial_group_id, initial_role_id)
        session = self.session
        row = (
            (
                await session.execute(
                    insert(volunteer_application_invites)
                    .values(
                        token=token,
                        email=email,
                        source="invite",
                        status=ApplicationState.NEW,
                        initial_group_id=initial_group_id,
                        initial_role_id=initial_role_id,
                        trial_shift_attended=False,
                    )
                    .returning(
                        volunteer_application_invites.c.id,
                        volunteer_application_invites.c.token,
                        volunteer_application_invites.c.email,
                        volunteer_application_invites.c.created_at,
                        volunteer_application_invites.c.initial_group_id,
                        volunteer_application_invites.c.initial_role_id,
                    )
                )
            )
            .mappings()
            .one()
        )
        names = await self._fetch_assignment_names(
            session,
            initial_group_id=row["initial_group_id"],
            initial_role_id=row["initial_role_id"],
        )
        return VolunteerApplicationInvite(
            registration_id=row["id"],
            token=row["token"],
            email=row["email"],
            created_at=row["created_at"],
            initial_group_id=row["initial_group_id"],
            initial_group_name=names["group_name"],
            initial_role_id=row["initial_role_id"],
            initial_role_name=names["role_name"],
        )

    async def find_public_prospect_groups_by_slugs(
        self, slugs: list[str]
    ) -> dict[str, PublicProspectGroup]:
        if not slugs:
            return {}
        stmt = select(groups.c.id, groups.c.slug, groups.c.name).where(
            groups.c.slug.in_(slugs)
        )
        session = self.session
        rows = (await session.execute(stmt)).mappings().all()
        return {
            row["slug"]: PublicProspectGroup(
                group_id=row["id"],
                slug=row["slug"],
                name=row["name"],
            )
            for row in rows
        }

    async def find_public_prospect_role_id(
        self, *, group_id: int, role_name: str
    ) -> int | None:
        return await self.session.scalar(
            select(assignment_roles.c.id)
            .where(
                assignment_roles.c.group_id == group_id,
                assignment_roles.c.name == role_name,
                assignment_roles.c.archived.is_(False),
            )
            .limit(1)
            .with_for_update(read=True)
        )

    async def lock_registration_emails(self, emails: list[str]) -> None:
        """Serialize registration writes until the request transaction commits."""
        if self.session.get_bind().dialect.name != "postgresql":
            return
        for email in sorted({email.strip().lower() for email in emails}):
            await self.session.execute(
                select(
                    func.pg_advisory_xact_lock(
                        func.hashtextextended("volunteer-registration:" + email, 0)
                    )
                )
            )

    async def get_approved_volunteer_id(self, application_id: int) -> int | None:
        return await self.session.scalar(
            select(volunteer_application_invites.c.promoted_volunteer_id).where(
                volunteer_application_invites.c.id == application_id,
                volunteer_application_invites.c.status == ApplicationState.VOLUNTEER,
                volunteer_application_invites.c.promoted_at.is_not(None),
            )
        )

    async def find_volunteer_id_by_email(self, email: str) -> int | None:
        ids = list(
            await self.session.scalars(
                select(volunteer_records.c.id)
                .where(
                    func.lower(func.coalesce(volunteer_records.c.email, ""))
                    == email.strip().lower(),
                )
                .limit(2)
            )
        )
        if len(ids) > 1:
            from app.domain.volunteer_applications.models import (
                VolunteerApplicationConflictError,
            )

            raise VolunteerApplicationConflictError(
                "Flere personoppføringer har denne e-postadressen. Kontakt en administrator."
            )
        return ids[0] if ids else None

    async def find_volunteer_ids_by_phone(self, phone: str | None) -> list[int]:
        normalized = normalize_phone_number(phone)
        if not normalized:
            return []
        return list(
            await self.session.scalars(
                select(volunteer_records.c.id)
                .where(volunteer_records.c.phone == normalized)
                .limit(2)
            )
        )

    async def find_active_registration_id_by_email(self, email: str) -> int | None:
        session = self.session
        return await session.scalar(
            select(volunteer_application_invites.c.id)
            .where(
                func.lower(func.coalesce(volunteer_application_invites.c.email, ""))
                == email.lower(),
                volunteer_application_invites.c.status != ApplicationState.VOLUNTEER,
                volunteer_application_invites.c.status
                != ApplicationState.NOT_VOLUNTEER,
            )
            .limit(1)
        )

    async def find_active_registration_for_target(
        self,
        email: str,
        *,
        group_id: int | None,
        role_id: int | None,
        exclude_id: int | None = None,
    ) -> int | None:
        stmt = select(volunteer_application_invites.c.id).where(
            func.lower(volunteer_application_invites.c.email) == email.strip().lower(),
            func.coalesce(
                volunteer_application_invites.c.initial_group_id,
                volunteer_application_invites.c.first_choice_group_id,
            ).is_not_distinct_from(group_id),
            volunteer_application_invites.c.initial_role_id.is_not_distinct_from(
                role_id
            ),
            volunteer_application_invites.c.status.not_in(
                [ApplicationState.VOLUNTEER, ApplicationState.NOT_VOLUNTEER]
            ),
        )
        if exclude_id is not None:
            stmt = stmt.where(volunteer_application_invites.c.id != exclude_id)
        return await self.session.scalar(
            stmt.order_by(volunteer_application_invites.c.id).limit(1)
        )

    async def has_target_membership(
        self,
        email: str,
        *,
        group_id: int,
        role_id: int | None,
        semester_code: int,
    ) -> bool:
        stmt = (
            select(role_assignments.c.id)
            .join(
                volunteer_records,
                volunteer_records.c.id == role_assignments.c.volunteer_id,
            )
            .where(
                func.lower(volunteer_records.c.email) == email.strip().lower(),
                role_assignments.c.group_id == group_id,
                role_assignments.c.semester == semester_code,
                role_assignments.c.contract_signed.is_(True),
            )
        )
        if role_id is not None:
            stmt = stmt.where(role_assignments.c.role_id == role_id)
        return await self.session.scalar(stmt.limit(1)) is not None

    async def get_friend_inviter(
        self, invitee_application_id: int
    ) -> VolunteerApplicationFriendRelationship | None:
        return (await self.list_friend_relationships([invitee_application_id])).get(
            invitee_application_id, (None, [])
        )[0]

    async def list_friend_invitees(
        self, inviter_application_id: int
    ) -> list[VolunteerApplicationFriendRelationship]:
        return (await self.list_friend_relationships([inviter_application_id])).get(
            inviter_application_id, (None, [])
        )[1]

    async def list_friend_relationships(
        self, application_ids: list[int]
    ) -> dict[
        int,
        tuple[
            VolunteerApplicationFriendRelationship | None,
            list[VolunteerApplicationFriendRelationship],
        ],
    ]:
        application_ids = list(dict.fromkeys(application_ids))
        relationships_by_application_id = {
            application_id: (None, []) for application_id in application_ids
        }
        if not application_ids:
            return relationships_by_application_id

        inviter_submission = volunteer_application_submissions.alias(
            "inviter_submission"
        )
        invitee_submission = volunteer_application_submissions.alias(
            "invitee_submission"
        )
        friend_invitation = volunteer_application_friend_invitations
        stmt = (
            select(
                friend_invitation.c.id,
                friend_invitation.c.inviter_application_id,
                friend_invitation.c.invitee_application_id,
                friend_invitation.c.inviter_name_snapshot,
                friend_invitation.c.inviter_email_snapshot,
                friend_invitation.c.invitee_email_snapshot,
                friend_invitation.c.created_at,
                friend_invitation.c.legacy_dropped_at,
                friend_invitation.c.legacy_dropped_by_user_account_id,
                inviter_submission.c.first_name.label("inviter_first_name"),
                inviter_submission.c.last_name.label("inviter_last_name"),
                invitee_submission.c.first_name.label("invitee_first_name"),
                invitee_submission.c.last_name.label("invitee_last_name"),
            )
            .select_from(
                friend_invitation.outerjoin(
                    inviter_submission,
                    inviter_submission.c.invite_id
                    == friend_invitation.c.inviter_application_id,
                ).outerjoin(
                    invitee_submission,
                    invitee_submission.c.invite_id
                    == friend_invitation.c.invitee_application_id,
                )
            )
            .where(
                or_(
                    friend_invitation.c.inviter_application_id.in_(application_ids),
                    friend_invitation.c.invitee_application_id.in_(application_ids),
                )
            )
            .order_by(friend_invitation.c.id.asc())
        )
        rows = (await self.session.execute(stmt)).mappings().all()
        for row in rows:
            relationship = _friend_relationship_from_row(row)
            if relationship.invitee_application_id in relationships_by_application_id:
                _, friend_invitees = relationships_by_application_id[
                    relationship.invitee_application_id
                ]
                relationships_by_application_id[relationship.invitee_application_id] = (
                    relationship,
                    friend_invitees,
                )
            if relationship.inviter_application_id in relationships_by_application_id:
                invited_by, friend_invitees = relationships_by_application_id[
                    relationship.inviter_application_id
                ]
                relationships_by_application_id[relationship.inviter_application_id] = (
                    invited_by,
                    [*friend_invitees, relationship],
                )
        return relationships_by_application_id

    async def list_group_admin_email_recipients(self, group_id: int) -> list[str]:
        stmt = (
            select(func.lower(user_accounts.c.email).label("email"))
            .select_from(
                group_admin_memberships.join(
                    user_accounts,
                    user_accounts.c.auth_user_id
                    == group_admin_memberships.c.auth_user_id,
                )
            )
            .where(
                group_admin_memberships.c.group_id == group_id,
                user_accounts.c.email.is_not(None),
                user_accounts.c.email != "",
            )
            .distinct()
            .order_by(func.lower(user_accounts.c.email))
        )
        session = self.session
        return [row for row in await session.scalars(stmt)]

    async def role_matches_group(self, *, role_id: int, group_id: int) -> bool:
        return bool(
            await self.fetch_scalar(
                select(assignment_roles.c.id)
                .where(
                    assignment_roles.c.id == role_id,
                    assignment_roles.c.group_id == group_id,
                    assignment_roles.c.archived.is_(False),
                )
                .with_for_update(read=True)
            )
        )

    async def _fetch_assignment_names(
        self,
        session: AsyncSession,
        *,
        initial_group_id: int | None,
        initial_role_id: int | None,
    ) -> dict[str, str | None]:
        if initial_group_id is None and initial_role_id is None:
            return {"group_name": None, "role_name": None}
        row = (
            (
                await session.execute(
                    select(
                        groups.c.name.label("group_name"),
                        assignment_roles.c.name.label("role_name"),
                    )
                    .select_from(
                        groups.outerjoin(
                            assignment_roles, assignment_roles.c.id == initial_role_id
                        )
                    )
                    .where(groups.c.id == initial_group_id)
                    .limit(1)
                )
            )
            .mappings()
            .first()
        )
        if row is None:
            return {"group_name": None, "role_name": None}
        return {"group_name": row["group_name"], "role_name": row["role_name"]}


def _friend_relationship_from_row(row) -> VolunteerApplicationFriendRelationship:
    inviter_name = _join_name(row["inviter_first_name"], row["inviter_last_name"])
    invitee_name = _join_name(row["invitee_first_name"], row["invitee_last_name"])
    return VolunteerApplicationFriendRelationship(
        relationship_id=row["id"],
        inviter_application_id=row["inviter_application_id"],
        invitee_application_id=row["invitee_application_id"],
        inviter_name=inviter_name or row["inviter_name_snapshot"],
        inviter_email=row["inviter_email_snapshot"],
        invitee_name=invitee_name,
        invitee_email=row["invitee_email_snapshot"],
        created_at=row["created_at"],
        legacy_dropped_at=row["legacy_dropped_at"],
        legacy_dropped_by_user_account_id=row["legacy_dropped_by_user_account_id"],
    )


def _join_name(first_name: str | None, last_name: str | None) -> str | None:
    name = " ".join(
        part.strip() for part in (first_name, last_name) if part and part.strip()
    )
    return name or None
