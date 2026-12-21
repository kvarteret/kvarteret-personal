from __future__ import annotations

from app.dependencies import get_settings
from app.domain.groups.directory import member_directory

from typing import Literal
from urllib.parse import parse_qs, quote, urlsplit

from fastapi import APIRouter, Depends, Form, HTTPException, Path, Request, status
from fastapi.responses import RedirectResponse
from sqlalchemy.exc import IntegrityError

from app.dependencies import (
    get_groups_service,
    get_semester_transfer_service,
    get_role_assignments_service,
    require_management_user,
)
from app.domain.groups.service import (
    POSTGRES_INT_MIN,
    POSTGRES_INT_MAX,
    GroupDeleteBlockedError,
    GroupHistoryNotFoundError,
    GroupRoleDeleteBlockedError,
    GroupsService,
)
from app.domain.role_assignments.semester_transfer import (
    InvalidTransferRoleError,
    InvalidTransferSourceError,
    SemesterTransferEntry,
    SemesterTransferService,
    TransferTargetConflictError,
)
from app.domain.role_assignments.models import (
    DuplicateRoleAssignmentError,
    InvalidRoleAssignmentError,
    UnavailableAssignmentRoleError,
    VolunteerNotFoundError,
)
from app.domain.role_assignments.service import RoleAssignmentsService
from app.web.route_helpers import blocked_http_exception, log_and_redirect
from app.web.routes.groups.pages import GROUP_HISTORY_EXPANDED_SEMESTERS, assignment_form_context, group_blocker_messages
from app.web.templates import templates

_GROUP_NOT_FOUND = "Group not found."

router = APIRouter()


@router.post("/groups")
async def groups_create(
    request: Request,
    name: str = Form(...),
    description: str | None = Form(default=None),
    active_until_semester: int = Form(...),
    parent_group_id: str | None = Form(default=None),
    discount_step: str | None = Form(default=None),
    active: str | None = Form(default=None),
    current_user=Depends(require_management_user),
    groups_service: GroupsService = Depends(get_groups_service),
):
    group_id = await groups_service.create_group(
        name=name,
        description=description,
        active=active == "true",
        active_until_semester=active_until_semester,
        parent_group_id=int(parent_group_id)
        if parent_group_id and parent_group_id.strip()
        else None,
        discount_step=int(discount_step)
        if discount_step and discount_step.strip()
        else None,
    )
    return log_and_redirect(
        request=request,
        user=current_user,
        action="group.create",
        subject_type="group",
        subject_id=group_id,
        redirect_path=f"/groups/{group_id}",
    )


@router.patch("/groups/{group_id}")
async def groups_update(
    request: Request,
    group_id: int,
    name: str = Form(...),
    description: str | None = Form(default=None),
    active_until_semester: int | None = Form(default=None),
    parent_group_id: str | None = Form(default=None),
    discount_step: str | None = Form(default=None),
    active: str | None = Form(default=None),
    recruitment_contact_email: str | None = Form(default=None),
    recruitment_contact_submitted: bool = Form(default=False),
    volunteer_ids: list[int] = Form(default=[]),
    current_user=Depends(require_management_user),
    groups_service: GroupsService = Depends(get_groups_service),
):
    resolved_active_until_semester = active_until_semester
    if resolved_active_until_semester is None:
        group = await groups_service.get_group_detail(group_id)
        if group is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail=_GROUP_NOT_FOUND
            )
        resolved_active_until_semester = group.active_until_semester
    updated = await groups_service.update_group(
        group_id,
        name=name,
        description=description,
        active=active == "true",
        active_until_semester=resolved_active_until_semester,
        parent_group_id=(
            int(parent_group_id)
            if parent_group_id
            and parent_group_id.strip()
            and int(parent_group_id) != group_id
            else None
        ),
        discount_step=int(discount_step)
        if discount_step and discount_step.strip()
        else None,
        recruitment_contact_email=recruitment_contact_email,
    )
    if not updated:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=_GROUP_NOT_FOUND
        )
    # Only touch the person when the edit form sent it; an empty selection clears it.
    if recruitment_contact_submitted:
        if len(volunteer_ids) > 1:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Velg nøyaktig én frivillig.",
            )
        try:
            await groups_service.set_recruitment_contact_volunteer(
                group_id, volunteer_ids[0] if volunteer_ids else None
            )
        except IntegrityError:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="Volunteer not found."
            )
    return log_and_redirect(
        request=request,
        user=current_user,
        action="group.update",
        subject_type="group",
        subject_id=group_id,
        redirect_path=f"/groups/{group_id}",
    )


@router.delete("/groups/{group_id}")
async def groups_delete(
    request: Request,
    group_id: int,
    current_user=Depends(require_management_user),
    groups_service: GroupsService = Depends(get_groups_service),
):
    try:
        deleted = await groups_service.delete_group(group_id)
    except GroupDeleteBlockedError as exc:
        raise blocked_http_exception(group_blocker_messages(exc.blockers)) from exc
    if not deleted:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=_GROUP_NOT_FOUND
        )
    return log_and_redirect(
        request=request,
        user=current_user,
        action="group.delete",
        subject_type="group",
        subject_id=group_id,
        redirect_path="/groups",
    )


@router.post("/groups/{group_id}/archive")
async def groups_archive(
    request: Request,
    group_id: int,
    current_user=Depends(require_management_user),
    groups_service: GroupsService = Depends(get_groups_service),
):
    archived = await groups_service.archive_group(group_id)
    if not archived:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=_GROUP_NOT_FOUND
        )
    return log_and_redirect(
        request=request,
        user=current_user,
        action="group.archive",
        subject_type="group",
        subject_id=group_id,
        redirect_path=f"/groups/{group_id}",
    )


@router.post("/groups/{group_id}/roles")
async def group_roles_create(
    request: Request,
    group_id: int = Path(..., ge=1, le=POSTGRES_INT_MAX),
    role_name: str = Form(...),
    pingvin_points: int = Form(..., ge=POSTGRES_INT_MIN, le=POSTGRES_INT_MAX),
    current_user=Depends(require_management_user),
    groups_service: GroupsService = Depends(get_groups_service),
):
    role_id = await groups_service.create_group_role(
        group_id,
        role_name=role_name,
        pingvin_points=pingvin_points,
    )
    if role_id is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=_GROUP_NOT_FOUND
        )
    return log_and_redirect(
        request=request,
        user=current_user,
        action="group_role.create",
        subject_type="group_role",
        subject_id=role_id,
        details={"group_id": group_id},
        redirect_path=f"/groups/{group_id}",
    )


@router.post("/groups/{group_id}/role-assignments")
async def group_role_assignments_create(
    request: Request,
    group_id: int,
    volunteer_ids: list[int] = Form(default=[]),
    role_id: str | None = Form(default=None),
    year: str | None = Form(default=None),
    term: str | None = Form(default=None),
    contract_signed: bool = Form(default=False),
    current_user=Depends(require_management_user),
    role_assignments_service: RoleAssignmentsService = Depends(get_role_assignments_service),
):
    parsed_role_id = _parse_required_int(role_id)
    parsed_year = _parse_required_int(year)
    parsed_term = _parse_required_int(term)
    if parsed_role_id is None or parsed_year is None or parsed_term is None:
        return _redirect_group_assignment_error(
            group_id, "Velg frivillig, verv og semester før du legger til i gruppen."
        )
    if not volunteer_ids:
        return _redirect_group_assignment_error(
            group_id, "Velg en frivillig før du legger til i gruppen."
        )
    if len(volunteer_ids) != 1:
        return _redirect_group_assignment_error(group_id, "Velg nøyaktig én frivillig.")
    parsed_volunteer_id = volunteer_ids[0]
    try:
        await role_assignments_service.add_role_assignment(
            volunteer_id=parsed_volunteer_id,
            group_id=group_id,
            role_id=parsed_role_id,
            year=parsed_year,
            term=parsed_term,
            contract_signed=contract_signed,
        )
    except VolunteerNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
        ) from exc
    except UnavailableAssignmentRoleError:
        return _redirect_group_assignment_error(group_id, "Velg et aktivt verv i den valgte gruppen.")
    except (DuplicateRoleAssignmentError, InvalidRoleAssignmentError) as exc:
        return _redirect_group_assignment_error(group_id, str(exc))
    return log_and_redirect(
        request=request,
        user=current_user,
        action="group_role_assignment.create",
        subject_type="group",
        subject_id=group_id,
        details={
            "volunteer_id": parsed_volunteer_id,
            "role_id": parsed_role_id,
            "year": parsed_year,
            "term": parsed_term,
        },
        redirect_path=f"/groups/{group_id}",
    )


def _parse_required_int(value: str | None) -> int | None:
    if value is None or not value.strip():
        return None
    try:
        return int(value)
    except ValueError:
        return None


def _redirect_group_assignment_error(group_id: int, message: str) -> RedirectResponse:
    return RedirectResponse(
        url=f"/groups/{group_id}?assignment_error={quote(message)}",
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.patch("/groups/{group_id}/roles/{role_id}")
async def group_roles_update(
    request: Request,
    group_id: int = Path(..., ge=1, le=POSTGRES_INT_MAX),
    role_id: int = Path(..., ge=1, le=POSTGRES_INT_MAX),
    role_name: str = Form(...),
    pingvin_points: int = Form(..., ge=POSTGRES_INT_MIN, le=POSTGRES_INT_MAX),
    current_user=Depends(require_management_user),
    groups_service: GroupsService = Depends(get_groups_service),
):
    updated = await groups_service.update_group_role(
        group_id,
        role_id,
        role_name=role_name,
        pingvin_points=pingvin_points,
    )
    if not updated:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Group role not found."
        )
    return log_and_redirect(
        request=request,
        user=current_user,
        action="group_role.update",
        subject_type="group_role",
        subject_id=role_id,
        details={"group_id": group_id},
        redirect_path=f"/groups/{group_id}",
    )


@router.post("/groups/{group_id}/roles/{role_id}/availability", include_in_schema=False)
async def group_role_availability(
    request: Request,
    group_id: int = Path(..., ge=1, le=POSTGRES_INT_MAX),
    role_id: int = Path(..., ge=1, le=POSTGRES_INT_MAX),
    action: Literal["archive", "restore"] = Form(...),
    current_user=Depends(require_management_user),
    groups_service: GroupsService = Depends(get_groups_service),
):
    changed = await groups_service.set_role_archived(
        group_id, role_id, archived=action == "archive", actor_id=current_user.user_account_id
    )
    if not changed:
        raise HTTPException(status_code=409, detail="Vervet er endret eller finnes ikke i gruppen.")
    return log_and_redirect(
        request=request,
        user=current_user,
        action=f"group_role.{action}",
        subject_type="group_role",
        subject_id=role_id,
        details={"group_id": group_id},
        redirect_path=f"/groups/{group_id}",
    )


@router.delete("/groups/{group_id}/roles/{role_id}")
async def group_roles_delete(
    request: Request,
    group_id: int,
    role_id: int,
    current_user=Depends(require_management_user),
    groups_service: GroupsService = Depends(get_groups_service),
):
    try:
        deleted = await groups_service.delete_group_role(group_id, role_id)
    except GroupRoleDeleteBlockedError as exc:
        raise blocked_http_exception(group_blocker_messages(exc.blockers)) from exc
    if not deleted:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Group role not found."
        )
    return log_and_redirect(
        request=request,
        user=current_user,
        action="group_role.delete",
        subject_type="group_role",
        subject_id=role_id,
        details={"group_id": group_id},
        redirect_path=f"/groups/{group_id}",
    )


@router.delete("/groups/{group_id}/history/{history_id}")
async def group_history_delete(
    request: Request,
    group_id: int,
    history_id: int,
    current_user=Depends(require_management_user),
    groups_service: GroupsService = Depends(get_groups_service),
):
    try:
        await groups_service.delete_group_history_entry(group_id, history_id)
    except GroupHistoryNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
        ) from exc
    if request.headers.get("HX-Request") == "true":
        group = await groups_service.get_group_detail(group_id)
        if group is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail=_GROUP_NOT_FOUND
            )
        directory = member_directory(group, get_settings(request).group_board)
        view = None
        if directory:
            query = urlsplit(request.headers.get("HX-Current-URL", "")).query
            view = parse_qs(query).get("view", [None])[0]
        if view == "settings":
            return templates.TemplateResponse(
                request,
                "components/groups/group_recent_history_panel.html",
                {
                    "current_user": current_user,
                    "group": group,
                    "directory": directory,
                    "can_manage_group": True,
                    "swap_oob": True,
                    **assignment_form_context(),
                },
            )
        history = await groups_service.get_group_history_by_semester(
            group_id, expanded_semesters=GROUP_HISTORY_EXPANDED_SEMESTERS
        )
        if view == "history":
            return templates.TemplateResponse(
                request,
                "components/groups/group_history.html",
                {
                    "current_user": current_user,
                    "group_id": group_id,
                    "history": history,
                    "can_manage_group": True,
                    "swap_oob": True,
                },
            )
        stats = await groups_service.get_group_semester_stats(group_id)
        retention = await groups_service.get_group_retention_stats(group_id)
        return templates.TemplateResponse(
            request,
            "components/groups/group_history_delete_oob.html",
            {
                "current_user": current_user,
                "group": group,
                "directory": directory,
                **assignment_form_context(),
                "group_id": group_id,
                "history": history,
                "stats": stats,
                "retention": retention,
                "can_manage_group": True,
                "swap_oob": True,
            },
        )
    return log_and_redirect(
        request=request,
        user=current_user,
        action="group_history.delete",
        subject_type="role_assignment",
        subject_id=history_id,
        details={"group_id": group_id},
        redirect_path=f"/groups/{group_id}",
    )


@router.post("/groups/{group_id}/semester-transfer")
async def groups_apply_semester_transfer(
    request: Request,
    group_id: int,
    source_semester: int = Form(..., ge=1, le=POSTGRES_INT_MAX),
    target_semester: int = Form(..., ge=1, le=POSTGRES_INT_MAX),
    source_rows: list[str] = Form(...),
    volunteer_ids: list[int] = Form(default=[]),
    role_ids: list[str] = Form(default=[]),
    current_user=Depends(require_management_user),
    transfer_service: SemesterTransferService = Depends(get_semester_transfer_service),
):
    if not len(role_ids) == len(volunteer_ids) == len(source_rows):
        raise HTTPException(status_code=422, detail="Velg et verv for hver frivillig.")
    entries = []
    for volunteer_id, raw_role_id, source_row in zip(
        volunteer_ids, role_ids, source_rows, strict=True
    ):
        role_id = _parse_required_int(raw_role_id)
        if role_id is None or not 1 <= role_id <= POSTGRES_INT_MAX:
            raise HTTPException(status_code=422, detail="Velg et aktivt verv for hver frivillig.")
        entries.append(
            SemesterTransferEntry(volunteer_id=volunteer_id, role_id=role_id, source_row=source_row)
        )
    try:
        inserted = await transfer_service.apply_transfer(
            group_id=group_id,
            source_semester=source_semester,
            target_semester=target_semester,
            entries=entries,
            actor_id=current_user.user_account_id,
        )
    except TransferTargetConflictError as exc:
        raise HTTPException(
            status_code=409,
            detail="Valgte verv stemmer ikke med eksisterende verv i målsemesteret. Ingen ble overført.",
        ) from exc
    except InvalidTransferSourceError as exc:
        raise HTTPException(
            status_code=409, detail="Kontroller semester og hent medlemslisten på nytt."
        ) from exc
    except InvalidTransferRoleError as exc:
        raise HTTPException(status_code=409, detail="Velg et aktivt verv i gruppen for hver frivillig.") from exc
    return log_and_redirect(
        request=request,
        user=current_user,
        action="group.apply_semester_transfer",
        subject_type="group",
        subject_id=group_id,
        details={"target_semester": target_semester, "entry_count": len(entries), "inserted_count": inserted},
        redirect_path=f"/groups/{group_id}",
    )
