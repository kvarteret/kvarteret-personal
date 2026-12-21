from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request, status

from app.auth.permissions import Permission, has_permission, require_permission
from app.dependencies import (
    get_courses_service,
    require_authenticated_user,
)
from app.domain.courses.service import CoursesService
from app.domain.volunteers.options import SEMESTER_TERM_OPTIONS
from app.errors import NotConfiguredError
from app.shared.semester import get_current_semester_code
from app.web.route_helpers import not_configured_http_exception
from app.web.templates import templates

router = APIRouter()


@router.get("/courses")
async def courses_index(
    request: Request,
    q: str | None = None,
    group: int = 0,
    state: Literal["all", "active", "inactive"] = "all",
    current_user=Depends(require_authenticated_user),
    courses_service: CoursesService = Depends(get_courses_service),
):
    try:
        overview = await courses_service.overview(
            group_id=group or None, semester=get_current_semester_code()
        )
        if group and group not in overview.groups:
            raise HTTPException(404, "Group not found.")
        term = (q or "").strip().casefold()
        courses = [
            c
            for c in overview.courses
            if (state == "all" or c.active == (state == "active"))
            and term in f"{c.name} {c.description or ''}".casefold()
        ]
    except NotConfiguredError:
        raise not_configured_http_exception(
            "Database-backed course views are not configured yet."
        )
    return templates.TemplateResponse(
        request,
        "pages/courses/courses.html",
        {
            "title": "Courses",
            "section": "courses",
            "current_user": current_user,
            "can_manage_course": has_permission(
                current_user, Permission.COURSE_EDIT_RECORDS
            ),
            "courses": courses,
            "overview": overview,
            "group": group,
            "state": state,
            "query": q or "",
        },
    )


@router.get(
    "/courses/new",
    dependencies=[Depends(require_permission(Permission.COURSE_EDIT_RECORDS))],
)
async def courses_new(
    request: Request,
    current_user=Depends(require_authenticated_user),
):
    return templates.TemplateResponse(
        request,
        "pages/courses/course_new.html",
        {
            "title": "Nytt kurs",
            "section": "courses",
            "current_user": current_user,
        },
    )


@router.get("/courses/{course_id}")
async def courses_detail(
    request: Request,
    course_id: int,
    alternative: int | None = None,
    current_user=Depends(require_authenticated_user),
    courses_service: CoursesService = Depends(get_courses_service),
):
    can_manage = has_permission(current_user, Permission.COURSE_GROUP_REQUIREMENTS)
    global_access = has_permission(current_user, Permission.COURSE_WRITE)
    try:
        course = await courses_service.get_course_detail(
            course_id,
            manager=current_user.auth_user_id
            if can_manage and not global_access
            else None,
            admin=global_access,
        )
    except NotConfiguredError:
        raise not_configured_http_exception(
            "Database-backed course views are not configured yet."
        )
    if course is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Course not found."
        )
    preview = (
        next((c for c in course.candidates if c.course_id == alternative), None)
        if global_access
        else None
    )
    return templates.TemplateResponse(
        request,
        "pages/courses/course_detail.html",
        {
            "title": course.name,
            "section": "courses",
            "current_user": current_user,
            "can_manage_course": has_permission(
                current_user, Permission.COURSE_EDIT_RECORDS
            ),
            "course": course,
            "is_admin": global_access,
            "can_delete": has_permission(current_user, Permission.COURSE_DELETE),
            "preview": preview,
            "default_completion_year": get_current_semester_code() // 10,
            "default_completion_term": get_current_semester_code() % 10,
            "semester_term_options": SEMESTER_TERM_OPTIONS,
            "completion_error": request.query_params.get("completion_error"),
        },
    )
