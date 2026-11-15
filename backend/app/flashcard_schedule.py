"""Leitner-style review scheduling for flashcards (T8).

A card sits in a box from 1 to MAX_BOX; higher boxes come back less often.
The student grades each review:

- again: back to box 1, due again right away;
- hard:  same box, due again tomorrow;
- good:  up one box;
- easy:  up two boxes.

Review state is keyed by `card_key` (a hash of the card's normalized text),
so a card keeps its schedule when a regenerated deck contains it again.
"""

import hashlib
import re
from datetime import datetime, timedelta

GRADES = ("again", "hard", "good", "easy")
MAX_BOX = 5
BOX_DAYS = {1: 1, 2: 2, 3: 4, 4: 8, 5: 16}


def next_review(box: int, grade: str, now: datetime) -> tuple[int, datetime]:
    """The card's new (box, due_at) after a review graded `grade` at `now`."""
    box = min(max(box, 1), MAX_BOX)
    if grade == "again":
        return 1, now
    if grade == "hard":
        return box, now + timedelta(days=1)
    if grade == "good":
        box = min(box + 1, MAX_BOX)
    elif grade == "easy":
        box = min(box + 2, MAX_BOX)
    else:
        raise ValueError(f"grade must be one of {GRADES}, got {grade!r}")
    return box, now + timedelta(days=BOX_DAYS[box])


def _normalize(text: str) -> str:
    return re.sub(r"\s+", " ", text).lower().strip()


def card_key(front: str, back: str) -> str:
    text = _normalize(front) + "\n" + _normalize(back)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()
