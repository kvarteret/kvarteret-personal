"""ShiftsService: the one internal service of Skiftlista.

Every function takes an ``actor``, except the daily job ``delete_old_messages``. A leader is an Admin, or a Gruppeadmin of the group or a group
above it. A volunteer acts only for themselves, and only in the groups they belong to.
This file only joins the parts: ``service_week.py`` for a leader's changes, ``service_volunteer.py``
for the volunteer, ``service_setup.py`` for a group's setup, and under them ``service_board.py`` and
``service_base.py``. They load facts (``facts.py``), apply the rules (``rules.py``) and write.
"""

from __future__ import annotations

from app.domain.shifts.service_week import WeekPlanningMixin
from app.domain.shifts.service_volunteer import VolunteerMixin
from app.domain.shifts.service_setup import GroupSetupMixin
from app.domain.shifts.service_wishes import DraftWishesMixin


class ShiftsService(WeekPlanningMixin, VolunteerMixin, GroupSetupMixin, DraftWishesMixin):
    """The shifts service."""
