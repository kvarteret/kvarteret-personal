from __future__ import annotations

from app.dependencies import get_settings
from app.domain.groups.directory import member_directory


from fastapi import APIRouter, Depends, HTTPException, Request, status

from app.auth.roles import UserRole
from app.dependencies import (
    get_groups_service,
    get_semester_transfer_service,
    require_management_user,
    require_authenticated_user,
)
from app.errors import NotConfiguredError
from app.observability import log_admin_activity
from app.domain.groups.queries import INVITATION_BLOCKER, directory_tree
from app.domain.groups.service import GroupsService
from app.shared.semester import get_current_semester_code
from app.domain.role_assignments.semester_transfer import SemesterTransferService
from app.domain.volunteers.options import SEMESTER_TERM_OPTIONS
from app.web.route_helpers import not_configured_http_exception
from app.web.templates import templates

_GROUP_PAGES_NOT_CONFIGURED = "Database-backed group views are not configured yet."

router = APIRouter()


def group_blocker_messages(blockers: list[str]) -> list[str]:
    return [
        "Vervet er brukt i en invitasjon og kan ikke slettes." if item == INVITATION_BLOCKER else item
        for item in blockers
    ]


@router.get("/groups")
async def groups_index(
    request: Request,
    q: str | None = None,
    current_user=Depends(require_authenticated_user),
    groups_service: GroupsService = Depends(get_groups_service),
):
    try:
        groups = await groups_service.list_groups(query=q, limit=100)
    except NotConfiguredError:
        raise not_configured_http_exception(_GROUP_PAGES_NOT_CONFIGURED)
    return templates.TemplateResponse(
        request,
        "pages/groups/groups.html",
        {
            "title": "Groups",
            "section": "groups",
            "current_user": current_user,
            "groups": groups,
            "active_tree": directory_tree(groups),
            "query": q or "",
        },
    )


@router.get("/groups/new")
async def groups_new(
    request: Request,
    current_user=Depends(require_management_user),
    groups_service: GroupsService = Depends(get_groups_service),
):
    try:
        group_options = await groups_service.list_groups(limit=500)
    except NotConfiguredError:
        raise not_configured_http_exception(_GROUP_PAGES_NOT_CONFIGURED)
    return templates.TemplateResponse(
        request,
        "pages/groups/group_new.html",
        {
            "title": "Ny gruppe",
            "section": "groups",
            "current_user": current_user,
            "group_options": group_options,
            "default_group_active_until": get_current_semester_code(),
        },
    )


def assignment_form_context() -> dict:
    year, term = divmod(get_current_semester_code(), 10)
    return {
        "default_assignment_year": year,
        "default_assignment_term": term,
        "semester_term_options": SEMESTER_TERM_OPTIONS,
    }


@router.get("/groups/{group_id}")
async def groups_detail(
    request: Request,
    group_id: int,
    current_user=Depends(require_authenticated_user),
    groups_service: GroupsService = Depends(get_groups_service),
):
    try:
        group = await groups_service.get_group_detail(group_id)
        group_options = await groups_service.list_groups(limit=500)
    except NotConfiguredError:
        raise not_configured_http_exception(_GROUP_PAGES_NOT_CONFIGURED)
    if group is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Group not found."
        )
    can_manage = current_user.role in {UserRole.ADMIN, UserRole.GROUP_ADMIN}
    return templates.TemplateResponse(
        request,
        "pages/groups/group_detail.html",
        {
            "title": group.name,
            "section": "groups",
            "current_user": current_user,
            "can_manage_group": can_manage,
            "group": group,
            "directory": member_directory(group, get_settings(request).group_board),
            "blocker_messages": group_blocker_messages,
            "group_options": [
                option for option in group_options if option.group_id != group.group_id
            ],
            **assignment_form_context(),
            "assignment_error": request.query_params.get("assignment_error"),
        },
    )


# Recent semesters render with their members; older ones load when expanded.
GROUP_HISTORY_EXPANDED_SEMESTERS = 2


@router.get("/groups/{group_id}/history")
async def groups_detail_history(
    request: Request,
    group_id: int,
    current_user=Depends(require_authenticated_user),
    groups_service: GroupsService = Depends(get_groups_service),
):
    try:
        history = await groups_service.get_group_history_by_semester(
            group_id, expanded_semesters=GROUP_HISTORY_EXPANDED_SEMESTERS
        )
    except NotConfiguredError:
        raise not_configured_http_exception(_GROUP_PAGES_NOT_CONFIGURED)
    can_manage = current_user.role in {UserRole.ADMIN, UserRole.GROUP_ADMIN}
    return templates.TemplateResponse(
        request,
        "components/groups/group_history.html",
        {
            "current_user": current_user,
            "history": history,
            "group_id": group_id,
            "can_manage_group": can_manage,
        },
    )


@router.get("/groups/{group_id}/history/semesters/{semester_code}")
async def groups_detail_history_semester(
    request: Request,
    group_id: int,
    semester_code: int,
    current_user=Depends(require_authenticated_user),
    groups_service: GroupsService = Depends(get_groups_service),
):
    try:
        semester_group = await groups_service.get_group_history_semester(
            group_id, semester_code
        )
    except NotConfiguredError:
        raise not_configured_http_exception(_GROUP_PAGES_NOT_CONFIGURED)
    return templates.TemplateResponse(
        request,
        "components/groups/group_history_members.html",
        {
            "current_user": current_user,
            "members": semester_group.members,
            "group_id": group_id,
            "can_manage_group": current_user.role
            in {UserRole.ADMIN, UserRole.GROUP_ADMIN},
        },
    )


@router.get("/groups/{group_id}/stats")
async def groups_detail_stats(
    request: Request,
    group_id: int,
    current_user=Depends(require_authenticated_user),
    groups_service: GroupsService = Depends(get_groups_service),
):
    try:
        stats = await groups_service.get_group_semester_stats(group_id)
        retention = await groups_service.get_group_retention_stats(group_id)
    except NotConfiguredError:
        raise not_configured_http_exception(_GROUP_PAGES_NOT_CONFIGURED)
    return templates.TemplateResponse(
        request,
        "components/groups/group_stats.html",
        {"current_user": current_user, "stats": stats, "retention": retention},
    )


@router.get("/groups/{group_id}/semester-transfer")
async def groups_semester_transfer(
    request: Request,
    group_id: int,
    source_semester: int | None = None,
    target_semester: int | None = None,
    current_user=Depends(require_management_user),
    transfer_service: SemesterTransferService = Depends(get_semester_transfer_service),
):
    preview = await transfer_service.preview_transfer(
        group_id=group_id,
        source_semester=source_semester,
        target_semester=target_semester,
    )
    log_admin_activity(
        request=request,
        user=current_user,
        action="group.preview_semester_transfer",
        subject_type="group",
        subject_id=group_id,
        details={
            "source_semester": preview.source_semester,
            "target_semester": preview.target_semester,
        },
    )
    return templates.TemplateResponse(
        request,
        "pages/groups/semester_transfer.html",
        {
            "title": f"Flytt til nytt semester · {preview.group_name}",
            "section": "groups",
            "current_user": current_user,
            "preview": preview,
        },
    )
