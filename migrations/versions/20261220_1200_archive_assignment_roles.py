"""Retire assignment choices without changing membership."""

import sqlalchemy as sa
from alembic import op

revision = "20261220_1200"
down_revision = "20261207_1200"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "assignment_roles",
        sa.Column("archived", sa.Boolean(), nullable=False, server_default=sa.false()),
        schema="public",
    )
    # Historic invitations may already have dangling IDs. Protect new writes
    # and referenced roles without rewriting or discarding those invitations.
    op.create_foreign_key(
        "fk_invite_initial_role",
        "volunteer_application_invites",
        "assignment_roles",
        ["initial_role_id"],
        ["id"],
        source_schema="public",
        referent_schema="public",
        postgresql_not_valid=True,
    )


def downgrade() -> None:
    op.drop_constraint(
        "fk_invite_initial_role", "volunteer_application_invites", schema="public", type_="foreignkey"
    )
    op.drop_column("assignment_roles", "archived", schema="public")
