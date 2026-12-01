"""Alternative dates with their own times (WM-139, Alex 2026-12-01).

`appointment_alternatives.start_time` and `end_time`: an alternative date of a Geplant Termin can
have its own start and end. Empty means the Termin's own times, so existing rows stay empty and
behave as before: nothing is backfilled.

Revision ID: 0020
Revises: 0019
Create Date: 2026-12-01
"""

import sqlalchemy as sa
from alembic import op

revision = "0020"
down_revision = "0019"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("appointment_alternatives", sa.Column("start_time", sa.Time()))
    op.add_column("appointment_alternatives", sa.Column("end_time", sa.Time()))


def downgrade() -> None:
    op.drop_column("appointment_alternatives", "end_time")
    op.drop_column("appointment_alternatives", "start_time")
