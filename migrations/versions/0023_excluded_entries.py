"""Exclude flag for Kontexte, Orte and Formate (WM-182): `excluded` on contexts, places, formats.

An excluded entry keeps its rows, but every Termin whose effective Kontext, Ort or Format is excluded
counts nowhere and is shown nowhere to the team (`db.Appointment.excluded`). An admin sets and lifts
the flag on the Stammdaten pages with a reason. Every existing entry starts as not excluded.

Revision ID: 0023
Revises: 0022
Create Date: 2026-12-02
"""

import sqlalchemy as sa
from alembic import op

revision = "0023"
down_revision = "0022"
branch_labels = None
depends_on = None

TABLES = ("contexts", "places", "formats")


def upgrade() -> None:
    for table in TABLES:
        op.add_column(table, sa.Column("excluded", sa.Boolean(), nullable=False, server_default="false"))


def downgrade() -> None:
    for table in TABLES:
        op.drop_column(table, "excluded")
