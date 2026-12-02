"""Weekly hours set by hand (WM-184): `weekly_hours_manual` on people.

With the flag set, the hourly Kimai job leaves `people.weekly_hours` alone (the Kursplaner plans
with fewer hours than the working contract in Kimai). An admin sets it on the Personen page. Every
existing person starts without it, so Kimai keeps setting the hours as before.

Revision ID: 0024
Revises: 0023
Create Date: 2026-12-02
"""

import sqlalchemy as sa
from alembic import op

revision = "0024"
down_revision = "0023"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "people", sa.Column("weekly_hours_manual", sa.Boolean(), nullable=False, server_default="false")
    )


def downgrade() -> None:
    op.drop_column("people", "weekly_hours_manual")
