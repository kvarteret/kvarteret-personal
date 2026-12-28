from __future__ import annotations


class CourseDeleteBlockedError(ValueError):
    def __init__(self, blockers: list[str]) -> None:
        super().__init__("Course deletion is blocked.")
        self.blockers = blockers


class InvalidCourseCompletionError(ValueError):
    pass


class DuplicateCourseCompletionError(ValueError):
    pass


class CourseCompletionNotFoundError(ValueError):
    pass


class InvalidCourseRequirementModeError(ValueError):
    def __init__(self, course_id: int, group_id: int, mode: str) -> None:
        super().__init__(
            f"Invalid requirement mode {mode!r} for course {course_id} in group {group_id}."
        )
        self.course_id = course_id
        self.group_id = group_id
        self.mode = mode


class CourseRequirementAccessDeniedError(Exception):
    def __init__(self, course_id: int, group_id: int) -> None:
        super().__init__(f"Cannot change requirements for course {course_id} in group {group_id}.")
        self.course_id = course_id
        self.group_id = group_id
