"""Tables owned by the courses module."""

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    Integer,
    Table,
    Text,
    true,
)

from app.db.metadata import public_metadata

courses = Table(
    "courses",
    public_metadata,
    Column("id", BigInteger, primary_key=True),
    Column("name", Text, nullable=False),
    Column("description", Text),
    Column("is_active", Boolean, nullable=False, server_default=true()),
    Column("created_at", DateTime(timezone=True)),
)

course_completions = Table(
    "course_completions",
    public_metadata,
    Column("id", BigInteger, primary_key=True),
    Column(
        "volunteer_id",
        BigInteger,
        ForeignKey("public.volunteer_records.id"),
        nullable=False,
    ),
    Column("course_id", BigInteger, ForeignKey("public.courses.id"), nullable=False),
    Column("completed_semester", Integer, nullable=False),
    Column("created_at", DateTime(timezone=True)),
)

group_course_requirements = Table(
    "group_course_requirements",
    public_metadata,
    Column("required", Boolean, nullable=False, server_default=true()),
    Column("course_id", BigInteger, ForeignKey("public.courses.id"), primary_key=True),
    Column("group_id", BigInteger, ForeignKey("public.groups.id"), primary_key=True),
)

course_equivalences = Table(
    "course_equivalences",
    public_metadata,
    Column(
        "first_id",
        BigInteger,
        ForeignKey("public.courses.id", ondelete="CASCADE"),
        primary_key=True,
    ),
    Column(
        "second_id",
        BigInteger,
        ForeignKey("public.courses.id", ondelete="CASCADE"),
        primary_key=True,
    ),
    CheckConstraint("first_id < second_id", name="course_pair_order"),
)
