from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, Response

from app.cache import TTLCache
from app.dependencies import (
    get_courses_service,
    get_groups_service,
    get_volunteers_service,
    require_authenticated_user,
    require_management_user,
)
from app.domain.courses.service import CoursesService
from app.domain.groups.service import GroupsService
from app.domain.volunteers.service import VolunteersService
from app.web.templates import templates

router = APIRouter()
_GROUP_OPTIONS_CACHE: TTLCache[str, list] = TTLCache(ttl_seconds=300, max_entries=4)
_COURSE_OPTIONS_CACHE: TTLCache[str, list] = TTLCache(ttl_seconds=300, max_entries=4)
# These module-level caches are not invalidated on group/course edits.
# That is acceptable for this low-volume admin UI because entries expire quickly.
GROUP_FILTER_LABELS = {
    "include_groups": "Inkluder grupper",
    "include_current_groups": "Inkluder aktive grupper",
    "exclude_groups": "Ekskluder grupper",
    "exclude_current_groups": "Ekskluder aktive grupper",
}
COURSE_FILTER_LABELS = {
    "include_courses": "Inkluder kurs",
    "exclude_courses": "Ekskluder kurs",
}


async def cached_group_options(groups_service: GroupsService) -> list:
    groups = _GROUP_OPTIONS_CACHE.get("all")
    if groups is None:
        groups = await groups_service.list_groups(limit=200)
        _GROUP_OPTIONS_CACHE.set("all", groups)
    return groups


async def cached_course_options(courses_service: CoursesService) -> list:
    courses = _COURSE_OPTIONS_CACHE.get("all")
    if courses is None:
        courses = await courses_service.list_courses(limit=200, include_inactive=True)
        _COURSE_OPTIONS_CACHE.set("all", courses)
    return courses


@router.get("/volunteers/search/options/groups")
async def volunteer_search_group_options(
    request: Request,
    field: str,
    selected: str | None = None,
    current_user=Depends(require_authenticated_user),
    groups_service: GroupsService = Depends(get_groups_service),
):
    labels = GROUP_FILTER_LABELS
    if field not in labels:
        return Response(status_code=400)
    groups = await cached_group_options(groups_service)
    return templates.TemplateResponse(
        request,
        "components/volunteers/search_filter_select.html",
        {
            "current_user": current_user,
            "field": field,
            "label": labels[field],
            "options": groups,
            "selected_ids": parse_selected_ids(selected),
            "value_attr": "group_id",
            "label_attr": "name",
        },
    )


@router.get("/volunteers/search/options/courses")
async def volunteer_search_course_options(
    request: Request,
    field: str,
    selected: str | None = None,
    current_user=Depends(require_authenticated_user),
    courses_service: CoursesService = Depends(get_courses_service),
):
    labels = COURSE_FILTER_LABELS
    if field not in labels:
        return Response(status_code=400)
    courses = await cached_course_options(courses_service)
    return templates.TemplateResponse(
        request,
        "components/volunteers/search_filter_select.html",
        {
            "current_user": current_user,
            "field": field,
            "label": labels[field],
            "options": courses,
            "selected_ids": parse_selected_ids(selected),
            "value_attr": "course_id",
            "label_attr": "name",
        },
    )


@router.get("/volunteers/search/options/typeahead")
async def volunteer_search_typeahead_options(
    q: str | None = None,
    current_user=Depends(require_management_user),
    volunteers_service: VolunteersService = Depends(get_volunteers_service),
):
    query = (q or "").strip()
    if len(query) < 2:
        return JSONResponse({"items": []})
    volunteers = await volunteers_service.list_volunteer_search_options(query, limit=12)
    return JSONResponse(
        {
            "items": [
                {
                    "volunteer_id": volunteer.volunteer_id,
                    "full_name": volunteer.full_name,
                }
                for volunteer in volunteers
            ]
        }
    )


def parse_selected_ids(value: str | None) -> list[int]:
    if not value:
        return []
    selected_ids: list[int] = []
    for item in value.split(","):
        stripped = item.strip()
        if not stripped:
            continue
        try:
            selected_ids.append(int(stripped))
        except ValueError:
            continue
    return selected_ids
