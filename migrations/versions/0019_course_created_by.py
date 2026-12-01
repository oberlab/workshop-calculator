"""Who created a course in the app (WM-138, Alex 2026-12-01).

`courses.created_by_id` is the person linked to the login that created the course. Existing courses
stay empty: nobody knows who created them, and nothing is guessed.

Revision ID: 0019
Revises: 0018
Create Date: 2026-12-01
"""

import sqlalchemy as sa
from alembic import op

revision = "0019"
down_revision = "0018"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "courses",
        sa.Column("created_by_id", sa.Integer(), sa.ForeignKey("people.id", name="fk_courses_created_by_id")),
    )
    op.create_index("ix_courses_created_by_id", "courses", ["created_by_id"])


def downgrade() -> None:
    op.drop_index("ix_courses_created_by_id", table_name="courses")
    op.drop_column("courses", "created_by_id")
