"""Preserve recurring Shift identity independently of display order.

A historical template may have changed or disappeared. Leave existing Shifts
unnumbered instead of inventing identity from the surviving schedule.
"""
from alembic import op

revision = "20261223_1600"
down_revision = "20261222_1818"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        ALTER TABLE public.shift_templates ADD COLUMN number_override smallint
        CONSTRAINT shift_templates_number_override_positive CHECK (number_override > 0)
    """)
    op.execute("""
        ALTER TABLE public.shifts ADD COLUMN shift_number smallint
        CONSTRAINT shifts_shift_number_positive CHECK (shift_number > 0)
    """)


def downgrade() -> None:
    op.drop_column("shifts", "shift_number", schema="public")
    op.drop_column("shift_templates", "number_override", schema="public")
