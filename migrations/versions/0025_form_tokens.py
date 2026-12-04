"""One-time form tokens (WM-186): `form_tokens`.

Every rendered form carries a random token; the first request with it records its result here, so a
second request with the same token (a double click, a resend) answers with that result instead of
acting again. The rows hold no personal data.

Revision ID: 0025
Revises: 0024
Create Date: 2026-12-04
"""

import sqlalchemy as sa
from alembic import op

revision = "0025"
down_revision = "0024"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "form_tokens",
        sa.Column("token", sa.String(64), primary_key=True),
        sa.Column("path", sa.Text(), nullable=False),
        sa.Column("status", sa.Integer(), nullable=True),
        sa.Column("location", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    op.create_index("ix_form_tokens_created_at", "form_tokens", ["created_at"])


def downgrade() -> None:
    op.drop_index("ix_form_tokens_created_at", table_name="form_tokens")
    op.drop_table("form_tokens")
