"""Keep simultaneous work restrictions after cover."""
from alembic import op

revision = "20261222_1818"
down_revision = "20261221_1313"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE shift_wishes ADD COLUMN planning_answer text")
    op.execute("ALTER TABLE shift_wishes ADD COLUMN planning_captured boolean NOT NULL DEFAULT false")
    op.execute("ALTER TABLE shift_wishes ADD COLUMN ask_withdrawn boolean NOT NULL DEFAULT false")
    # Match requests() at the publication boundary. The prior Wish for a legacy
    # Ask, withdrawal or self-take was overwritten and cannot be reconstructed.
    op.execute("""
        UPDATE public.shift_wishes AS wish
        SET planning_captured = true, ask_withdrawn = (wish.answer IS NOT DISTINCT FROM 'cannot')
        FROM public.shifts AS s JOIN public.shift_weeks AS w
          ON w.group_id = s.group_id
         AND w.week_start = date_trunc('week', s.starts_at AT TIME ZONE 'Europe/Oslo')::date
        WHERE wish.shift_id = s.id AND w.state = 'published'
          AND (w.published_at IS NULL OR wish.updated_at >= w.published_at)
    """)
    op.execute("""
        CREATE TABLE shift_absences (
            placement_id bigint PRIMARY KEY,
            volunteer_id bigint NOT NULL REFERENCES volunteer_records(id) ON DELETE CASCADE,
            group_id bigint NOT NULL REFERENCES groups(id) ON DELETE CASCADE,
            shift_id bigint NOT NULL REFERENCES shifts(id) ON DELETE CASCADE,
            starts_at timestamptz NOT NULL,
            ends_at timestamptz NOT NULL
        )
    """)
    op.execute("CREATE INDEX shift_absences_volunteer_idx ON shift_absences(volunteer_id, ends_at)")
    op.execute("""
        INSERT INTO shift_absences
        SELECT p.id, p.volunteer_id, s.group_id, s.id,
               coalesce(p.arrives_at, s.starts_at), coalesce(p.leaves_at, s.ends_at)
        FROM shift_placements p JOIN shift_places f ON f.id = p.place_id
        JOIN shifts s ON s.id = f.shift_id WHERE p.absent
    """)
    op.execute("""
        CREATE TABLE shift_absence_approvals (
            absence_id bigint REFERENCES shift_absences(placement_id) ON DELETE CASCADE,
            place_id bigint REFERENCES shift_places(id) ON DELETE CASCADE,
            placement_id bigint REFERENCES shift_placements(id) ON DELETE CASCADE,
            approved_by uuid NOT NULL,
            created_at timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (absence_id, place_id)
        )
    """)

    for table in ("shift_absences", "shift_absence_approvals"):
        op.execute(f"ALTER TABLE public.{table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"REVOKE ALL ON public.{table} FROM PUBLIC, anon, authenticated")


def downgrade() -> None:
    op.drop_column("shift_wishes", "ask_withdrawn")
    op.drop_column("shift_wishes", "planning_captured")
    op.drop_column("shift_wishes", "planning_answer")
    op.drop_table("shift_absence_approvals")
    op.drop_table("shift_absences")
