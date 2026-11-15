"""Flashcard review state (T8).

One row per distinct card the student has reviewed, keyed by a hash of the
card's normalized text (app/flashcard_schedule.card_key) so the schedule
survives a regenerated deck that contains the same card. Grades and due
dates are the student's own data, not model output.
"""

from datetime import datetime

from sqlalchemy import JSON, DateTime, Integer, String, func
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class FlashcardReview(Base):
    __tablename__ = "flashcard_reviews"

    id: Mapped[int] = mapped_column(primary_key=True)
    card_key: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    # The verified card_item payload as last reviewed (front, back, topic,
    # source_refs), so due cards render without their original run.
    card_payload: Mapped[dict] = mapped_column(JSON)
    # The output item last graded; a due card is graded against it while it
    # still exists and is verified.
    output_item_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    lecture_number: Mapped[int | None] = mapped_column(
        Integer, nullable=True, index=True
    )
    box: Mapped[int] = mapped_column(Integer, default=1)
    review_count: Mapped[int] = mapped_column(Integer, default=0)
    last_grade: Mapped[str | None] = mapped_column(String(8), nullable=True)
    due_at: Mapped[datetime] = mapped_column(DateTime, index=True)
    last_reviewed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
