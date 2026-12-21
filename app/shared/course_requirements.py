"""Resolve one course at a time, starting with the target group."""

from collections.abc import Iterable


def requirement_source(chain: Iterable[int], settings: dict[int, bool]) -> int | None:
    return next((group for group in chain if group in settings), None)
