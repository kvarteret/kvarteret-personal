from __future__ import annotations

from typing import Literal
from urllib.parse import quote

from fastapi import APIRouter, Depends, Form, HTTPException, Request, status
from fastapi.responses import RedirectResponse

from app.auth.permissions import Permission, has_permission, require_permission
from app.dependencies import (
    get_courses_service,
    require_admin_user,
    require_authenticated_user,
    require_management_user,
)
from app.domain.courses.errors import CourseRequirementAccessDeniedError
from app.domain.courses.service import (
    CourseCompletionNotFoundError,
    CourseDeleteBlockedError,
    CoursesService,
    DuplicateCourseCompletionError,
    InvalidCourseCompletionError,
)
from app.web.route_helpers import blocked_http_exception, log_and_redirect

router = APIRouter()


@router.post(
    "/courses",
    dependencies=[Depends(require_permission(Permission.COURSE_EDIT_RECORDS))],
)
async def courses_create(
    request: Request,
    name: str = Form(...),
    description: str | None = Form(default=None),
    current_user=Depends(require_management_user),
    courses_service: CoursesService = Depends(get_courses_service),
):
    course_id = await courses_service.create_course(name=name, description=description)
    return log_and_redirect(
        request=request,
        user=current_user,
        action="course.create",
        subject_type="course",
        subject_id=course_id,
        redirect_path=f"/courses/{course_id}",
    )


@router.patch(
    "/courses/{course_id}",
    dependencies=[Depends(require_permission(Permission.COURSE_EDIT_RECORDS))],
)
async def courses_update(
    request: Request,
    course_id: int,
    name: str = Form(...),
    description: str | None = Form(default=None),
    current_user=Depends(require_management_user),
    courses_service: CoursesService = Depends(get_courses_service),
):
    updated = await courses_service.update_course(
        course_id, name=name, description=description
    )
    if not updated:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Course not found."
        )
    return log_and_redirect(
        request=request,
        user=current_user,
        action="course.update",
        subject_type="course",
        subject_id=course_id,
        redirect_path=f"/courses/{course_id}",
    )


@router.delete(
    "/courses/{course_id}",
    dependencies=[Depends(require_permission(Permission.COURSE_DELETE))],
)
async def courses_delete(
    request: Request,
    course_id: int,
    current_user=Depends(require_admin_user),
    courses_service: CoursesService = Depends(get_courses_service),
):
    try:
        deleted = await courses_service.delete_course(course_id)
    except CourseDeleteBlockedError as exc:
        raise blocked_http_exception(exc.blockers) from exc
    if not deleted:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Course not found."
        )
    return log_and_redirect(
        request=request,
        user=current_user,
        action="course.delete",
        subject_type="course",
        subject_id=course_id,
        redirect_path="/courses",
    )


@router.post(
    "/courses/{course_id}/completions",
    dependencies=[Depends(require_permission(Permission.COURSE_EDIT_RECORDS))],
)
async def courses_add_completion(
    request: Request,
    course_id: int,
    volunteer_ids: list[int] = Form(default=[]),
    year: int = Form(...),
    term: int = Form(...),
    current_user=Depends(require_management_user),
    courses_service: CoursesService = Depends(get_courses_service),
):
    try:
        created_count = await courses_service.create_course_completions(
            course_id=course_id,
            volunteer_ids=volunteer_ids,
            year=year,
            term=term,
        )
    except HTTPException:
        raise
    except (DuplicateCourseCompletionError, InvalidCourseCompletionError) as exc:
        return RedirectResponse(
            url=f"/courses/{course_id}?completion_error={quote(str(exc))}",
            status_code=status.HTTP_303_SEE_OTHER,
        )
    return log_and_redirect(
        request=request,
        user=current_user,
        action="course_completion.create",
        subject_type="course",
        subject_id=course_id,
        details={
            "volunteer_ids": volunteer_ids,
            "created_count": created_count,
            "year": year,
            "term": term,
        },
        redirect_path=f"/courses/{course_id}",
    )


@router.delete(
    "/courses/{course_id}/completions/{completion_id}",
    dependencies=[Depends(require_permission(Permission.COURSE_EDIT_RECORDS))],
)
async def courses_delete_completion(
    request: Request,
    course_id: int,
    completion_id: int,
    current_user=Depends(require_management_user),
    courses_service: CoursesService = Depends(get_courses_service),
):
    try:
        await courses_service.delete_course_completion(
            course_id=course_id, completion_id=completion_id
        )
    except CourseCompletionNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
        ) from exc
    return log_and_redirect(
        request=request,
        user=current_user,
        action="course_completion.delete",
        subject_type="course_completion",
        subject_id=completion_id,
        details={"course_id": course_id},
        redirect_path=f"/courses/{course_id}",
    )


def _saved(request, user, course_id, found, action, details, anchor):
    if not found:
        raise HTTPException(status_code=404, detail="Course or group not found.")
    return log_and_redirect(
        request=request,
        user=user,
        action=f"course.{action}",
        subject_type="course",
        subject_id=course_id,
        details=details,
        redirect_path=f"/courses/{course_id}#{anchor}",
    )


@router.post(
    "/courses/{course_id}/status",
    dependencies=[Depends(require_permission(Permission.COURSE_WRITE))],
)
async def course_status(
    request: Request,
    course_id: int,
    active: bool = Form(...),
    user=Depends(require_authenticated_user),
    service: CoursesService = Depends(get_courses_service),
):
    found = await service.set_active(course_id, active)
    return _saved(
        request, user, course_id, found, "status", {"active": active}, "status"
    )


@router.post(
    "/courses/{course_id}/equivalents",
    dependencies=[Depends(require_permission(Permission.COURSE_WRITE))],
)
async def course_equivalent(
    request: Request,
    course_id: int,
    other: int = Form(...),
    enabled: bool = Form(...),
    user=Depends(require_authenticated_user),
    service: CoursesService = Depends(get_courses_service),
):
    found = await service.set_equivalence(course_id, other, enabled)
    return _saved(
        request,
        user,
        course_id,
        found,
        "equivalence",
        {"other": other, "enabled": enabled},
        "equivalents",
    )


@router.post(
    "/courses/{course_id}/requirements",
    dependencies=[Depends(require_permission(Permission.COURSE_GROUP_REQUIREMENTS))],
)
async def course_requirement(
    request: Request,
    course_id: int,
    group: int = Form(...),
    mode: Literal["on", "off", "inherit"] = Form(...),
    user=Depends(require_authenticated_user),
    service: CoursesService = Depends(get_courses_service),
):
    try:
        found = await service.set_requirement(
            course_id,
            group,
            mode,
            manager=user.auth_user_id,
            admin=has_permission(user, Permission.COURSE_WRITE),
        )
    except CourseRequirementAccessDeniedError as exc:
        raise HTTPException(status_code=403, detail="Group access required.") from exc
    return _saved(
        request,
        user,
        course_id,
        found,
        "requirement",
        {"group": group, "mode": mode},
        "requirements",
    )
