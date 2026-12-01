"""First name, last name and an optional display name for people (Alex, 2026-12-01).

The team part shows the display name or else the first name; the full name stays on the Personen
page. Existing names are split at the first space: the first word is the first name, the rest the
last name (a single word, e.g. a legacy first name, has no last name). `name` stays the full name.

Revision ID: 0018
Revises: 0017
Create Date: 2026-12-01
"""

import sqlalchemy as sa
from alembic import op

revision = "0018"
down_revision = "0017"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("people", sa.Column("first_name", sa.Text(), nullable=True))
    op.add_column("people", sa.Column("last_name", sa.Text(), nullable=True))
    op.add_column("people", sa.Column("display_name", sa.Text(), nullable=True))
    op.execute(
        "UPDATE people SET first_name = split_part(name, ' ', 1), "
        "last_name = nullif(substr(name, length(split_part(name, ' ', 1)) + 2), '')"
    )
    op.alter_column("people", "first_name", nullable=False)


def downgrade() -> None:
    op.drop_column("people", "display_name")
    op.drop_column("people", "last_name")
    op.drop_column("people", "first_name")
