"""flashcard_reviews table (T8)

Revision ID: 003
Revises: 002
Create Date: 2026-11-14

"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "003"
down_revision: Union[str, None] = "002"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "flashcard_reviews",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("card_key", sa.String(64), nullable=False),
        sa.Column("card_payload", sa.JSON(), nullable=False),
        sa.Column("output_item_id", sa.Integer(), nullable=True),
        sa.Column("lecture_number", sa.Integer(), nullable=True),
        sa.Column("box", sa.Integer(), nullable=False),
        sa.Column("review_count", sa.Integer(), nullable=False),
        sa.Column("last_grade", sa.String(8), nullable=True),
        sa.Column("due_at", sa.DateTime(), nullable=False),
        sa.Column("last_reviewed_at", sa.DateTime(), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False
        ),
    )
    op.create_index(
        "ix_flashcard_reviews_card_key", "flashcard_reviews", ["card_key"], unique=True
    )
    op.create_index(
        "ix_flashcard_reviews_lecture_number", "flashcard_reviews", ["lecture_number"]
    )
    op.create_index("ix_flashcard_reviews_due_at", "flashcard_reviews", ["due_at"])


def downgrade() -> None:
    op.drop_index("ix_flashcard_reviews_due_at", table_name="flashcard_reviews")
    op.drop_index("ix_flashcard_reviews_lecture_number", table_name="flashcard_reviews")
    op.drop_index("ix_flashcard_reviews_card_key", table_name="flashcard_reviews")
    op.drop_table("flashcard_reviews")
