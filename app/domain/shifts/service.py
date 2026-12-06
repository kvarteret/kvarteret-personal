"""ShiftsService: the one internal service of Skiftlista.

Every function takes an ``actor``. A leader is an Admin, or a Gruppeadmin of the group or a group
above it. A volunteer acts only for themselves, and only in the groups they belong to.
The rules live in ``rules.py``; this file loads facts, applies the rules and writes.
"""

from __future__ import annotations

from app.domain.shifts.service_week import WeekPlanningMixin
from app.domain.shifts.service_volunteer import VolunteerMixin
from app.domain.shifts.service_setup import GroupSetupMixin


class ShiftsService(WeekPlanningMixin, VolunteerMixin, GroupSetupMixin):
    """The shifts service."""
