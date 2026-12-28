"""Errors for position management (role assignments and course completions)."""

from __future__ import annotations


class RoleAssignmentsError(RuntimeError):
    pass


class VolunteerNotFoundError(RoleAssignmentsError):
    pass


class InvalidCourseCompletionError(RoleAssignmentsError):
    pass


class DuplicateCourseCompletionError(RoleAssignmentsError):
    pass


class CourseCompletionNotFoundError(RoleAssignmentsError):
    pass


class InvalidRoleAssignmentError(RoleAssignmentsError):
    pass


class UnavailableAssignmentRoleError(InvalidRoleAssignmentError):
    def __init__(self, group_id: int, role_id: int) -> None:
        super().__init__(f"Role {role_id} is not active in group {group_id}.")


class DuplicateRoleAssignmentError(RoleAssignmentsError):
    pass


class RoleAssignmentNotFoundError(RoleAssignmentsError):
    pass
