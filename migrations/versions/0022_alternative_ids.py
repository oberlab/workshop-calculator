"""Alternatives on the same day at other times (WM-139, Alex 2026-12-01).

`appointment_alternatives` gets its own key `id` instead of (appointment_id, date), so an
alternative can be on the Termin's own date, or two on one date, as long as the times differ.
Existing rows keep their data and get an id; `appointment_id` keeps an index of its own.

The downgrade restores the old key. It refuses while a Termin has two alternatives on one date (the
old key cannot hold them) and names those Termine and dates: nothing is merged or deleted
automatically, a person removes the extra alternatives first.

Revision ID: 0022
Revises: 0021
Create Date: 2026-12-01
"""

import sqlalchemy as sa
from alembic import op

revision = "0022"
down_revision = "0021"
branch_labels = None
depends_on = None

INDEX = "ix_appointment_alternatives_appointment_id"


def upgrade() -> None:
    op.drop_constraint("appointment_alternatives_pkey", "appointment_alternatives", type_="primary")
    # SERIAL numbers the existing rows; in the old key's order, so ids follow the dates.
    op.execute("ALTER TABLE appointment_alternatives ADD COLUMN id SERIAL")
    op.execute(
        "UPDATE appointment_alternatives a SET id = n.rn FROM ("
        " SELECT appointment_id, date, row_number() OVER (ORDER BY appointment_id, date) AS rn"
        " FROM appointment_alternatives) n"
        " WHERE a.appointment_id = n.appointment_id AND a.date = n.date"
    )
    op.execute(
        "SELECT setval(pg_get_serial_sequence('appointment_alternatives', 'id'),"
        " coalesce((SELECT max(id) FROM appointment_alternatives), 0) + 1, false)"
    )
    op.create_primary_key("appointment_alternatives_pkey", "appointment_alternatives", ["id"])
    op.create_index(INDEX, "appointment_alternatives", ["appointment_id"])


def downgrade() -> None:
    shared = (
        op.get_bind()
        .execute(
            sa.text(
                "SELECT appointment_id, date, count(*) FROM appointment_alternatives"
                " GROUP BY appointment_id, date HAVING count(*) > 1 ORDER BY appointment_id, date"
            )
        )
        .all()
    )
    if shared:
        which = "; ".join(f"Termin {t} am {d:%d.%m.%Y} ({n} Alternativen)" for t, d, n in shared)
        raise RuntimeError(
            "Downgrade below 0022 refused: these Termine have several alternatives on one date, which"
            f" the old key cannot hold. Remove the extra alternatives first (course page): {which}"
        )
    op.drop_index(INDEX, "appointment_alternatives")
    op.drop_constraint("appointment_alternatives_pkey", "appointment_alternatives", type_="primary")
    op.drop_column("appointment_alternatives", "id")
    op.create_primary_key(
        "appointment_alternatives_pkey", "appointment_alternatives", ["appointment_id", "date"]
    )
