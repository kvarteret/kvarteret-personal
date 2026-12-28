"""Keep explicit blanks distinct from weekday defaults."""

import sqlalchemy as sa
from alembic import op

revision = "20261221_1313"
down_revision = "20261221_1200"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.alter_column("shift_wishes", "answer", nullable=True)
    op.add_column(
        "shift_wishes", sa.Column("inherit", sa.Boolean(), nullable=False, server_default=sa.false())
    )


def downgrade() -> None:
    # Older versions have no way to suppress a weekday default.
    if op.get_bind().scalar(sa.text(
        "SELECT EXISTS (SELECT 1 FROM shift_wishes WHERE answer IS NULL OR inherit)"
    )):
        raise RuntimeError("Restore the saved Wish state before downgrading explicit blanks.")
    op.drop_column("shift_wishes", "inherit")
    op.alter_column("shift_wishes", "answer", nullable=False)
