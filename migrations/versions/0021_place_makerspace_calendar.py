"""Internal Oberlab calendar flag on places (WM-163).

Termine at a place marked "Im internen Oberlab Kalender" also get an event in the internal Oberlab
(makerspace) calendar (CALDAV_INTERNAL_URL). No place is marked after the migration.

Note: WM-139 adds 0020 in parallel. This revision revises 0019 for now and is re-chained to 0020
(down_revision = "0020") when both branches are merged.

Revision ID: 0021
Revises: 0019
Create Date: 2026-12-01
"""

import sqlalchemy as sa
from alembic import op

revision = "0021"
down_revision = "0019"  # re-chained to "0020" when merged with WM-139
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "places", sa.Column("makerspace_calendar", sa.Boolean(), nullable=False, server_default="false")
    )


def downgrade() -> None:
    op.drop_column("places", "makerspace_calendar")
