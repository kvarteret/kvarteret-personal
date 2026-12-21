"""Preserve existing active courses and requirements."""

import sqlalchemy as sa
from alembic import op

revision = "20261221_1200"
down_revision = "20261220_1200"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "course_equivalences",
        sa.Column(
            "first_id",
            sa.BigInteger(),
            sa.ForeignKey("public.courses.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column(
            "second_id",
            sa.BigInteger(),
            sa.ForeignKey("public.courses.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.CheckConstraint("first_id < second_id", name="course_pair_order"),
        schema="public",
    )
    op.execute("ALTER TABLE public.course_equivalences ENABLE ROW LEVEL SECURITY")
    op.execute(
        "REVOKE ALL ON public.course_equivalences FROM PUBLIC, anon, authenticated"
    )
    op.add_column(
        "group_course_requirements",
        sa.Column("required", sa.Boolean(), nullable=False, server_default=sa.true()),
    )
    op.add_column(
        "courses",
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
    )

    op.execute("""
        CREATE OR REPLACE VIEW agent.courses AS
        SELECT id, name, description, is_active FROM public.courses
    """)
    # Start at every explicit requirement. A local choice stops propagation
    # from above. UNION also terminates for malformed cyclic group trees.
    op.execute("""
        CREATE OR REPLACE VIEW agent.group_course_requirements AS
        WITH RECURSIVE effective(course_id, group_id) AS (
            SELECT r.course_id, r.group_id
            FROM public.group_course_requirements r
            JOIN public.courses c ON c.id = r.course_id
            WHERE c.is_active AND r.required
            UNION
            SELECT e.course_id, g.id
            FROM effective e
            JOIN public.groups g ON g.parent_group_id = e.group_id
            LEFT JOIN public.group_course_requirements local_rule
              ON local_rule.course_id = e.course_id AND local_rule.group_id = g.id
            WHERE local_rule.group_id IS NULL
        )
        SELECT course_id, group_id FROM effective
    """)


def downgrade() -> None:
    op.execute("""
        CREATE OR REPLACE VIEW agent.group_course_requirements AS
        SELECT course_id, group_id FROM public.group_course_requirements
    """)
    op.execute("DROP VIEW agent.courses")
    op.execute(
        "CREATE VIEW agent.courses AS SELECT id, name, description FROM public.courses"
    )
    op.execute("GRANT SELECT ON agent.courses TO agent_reader")
    # Older versions treat every row as a positive requirement.
    op.execute("DELETE FROM public.group_course_requirements WHERE NOT required")
    op.drop_table("course_equivalences", schema="public")
    op.drop_column("group_course_requirements", "required")
    op.drop_column("courses", "is_active")
