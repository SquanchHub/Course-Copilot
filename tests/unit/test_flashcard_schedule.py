"""Leitner scheduling for flashcard reviews (T8)."""

from datetime import datetime, timedelta

import pytest

from app.flashcard_schedule import BOX_DAYS, MAX_BOX, card_key, next_review

NOW = datetime(2026, 11, 14, 12, 0, 0)


def test_again_sends_the_card_back_to_box_one_and_due_now():
    assert next_review(4, "again", NOW) == (1, NOW)


def test_hard_keeps_the_box_and_comes_back_tomorrow():
    assert next_review(3, "hard", NOW) == (3, NOW + timedelta(days=1))


def test_good_moves_up_one_box():
    box, due = next_review(1, "good", NOW)
    assert box == 2
    assert due == NOW + timedelta(days=BOX_DAYS[2])


def test_easy_moves_up_two_boxes():
    box, due = next_review(1, "easy", NOW)
    assert box == 3
    assert due == NOW + timedelta(days=BOX_DAYS[3])


def test_boxes_are_capped():
    assert next_review(MAX_BOX, "easy", NOW)[0] == MAX_BOX
    assert next_review(MAX_BOX - 1, "easy", NOW)[0] == MAX_BOX


def test_intervals_grow_with_the_box():
    days = [BOX_DAYS[b] for b in range(1, MAX_BOX + 1)]
    assert days == sorted(days) and len(set(days)) == len(days)


def test_unknown_grade_is_rejected():
    with pytest.raises(ValueError):
        next_review(1, "meh", NOW)


def test_card_key_ignores_case_and_whitespace_but_not_content():
    a = card_key("What is  recursion?", "A function calling itself.")
    assert a == card_key(" what is recursion? ", "a function calling itself.")
    assert a != card_key("What is recursion?", "Something else.")
    assert len(a) == 64
