from datetime import date, time

import pytest

from tools.keys import (
    PHONE,
    idempotency_key,
    mask_phone,
    normalize_booking_code,
    normalize_phone,
)

DAY, AT = date(2031, 1, 6), time(10, 15)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("9876543210", "+919876543210"),
        ("98765 43210", "+919876543210"),
        ("+91 98765-43210", "+919876543210"),
        ("09876543210", "+919876543210"),
        ("919876543210", "+919876543210"),
        ("0091 98765 43210", "+919876543210"),
        ("(98765) 43210", "+919876543210"),
        ("+919876543210", "+919876543210"),
    ],
)
def test_normalize_phone_accepts_common_spoken_formats(raw, expected):
    result = normalize_phone(raw)
    assert result == expected
    assert PHONE.match(result)  # always satisfies the database CHECK constraint


@pytest.mark.parametrize(
    "raw",
    ["", "12345", "5876543210", "98765432101", "abc", "+0123456789", "+91 98765",
     "+1 (415) 555-2671", "+447911123456", "+915876543210"],
)  # fmt: skip
def test_normalize_phone_rejects_bad_and_foreign_numbers_without_echoing_them(raw):
    with pytest.raises(ValueError) as err:
        normalize_phone(raw)
    assert raw not in str(err.value) or raw == ""  # privacy: input never in the message


@pytest.mark.parametrize(
    "raw", ["MRC-4821", "mrc-4821", "mrc 4821", "M R C 4 8 2 1", "4821", " MRC4821 "]
)
def test_a_spoken_booking_code_is_understood(raw):
    assert normalize_booking_code(raw) == "MRC-4821"


@pytest.mark.parametrize("raw", ["", "MRC-48", "MRC-48211", "no code"])
def test_a_bad_booking_code_is_refused(raw):
    with pytest.raises(ValueError):
        normalize_booking_code(raw)


def test_mask_phone_keeps_only_last_four():
    assert mask_phone("+919876543210") == "******3210"


def test_key_is_deterministic_64_hex():
    a = idempotency_key("book", 1, 2, DAY, AT, "9876543210")
    assert a == idempotency_key("book", 1, 2, DAY, AT, "9876543210")
    assert len(a) == 64 and int(a, 16) >= 0


def test_key_ignores_phone_spelling():
    base = idempotency_key("book", 1, 2, DAY, AT, "9876543210")
    assert base == idempotency_key("book", 1, 2, DAY, AT, "+91 98765 43210")


@pytest.mark.parametrize(
    "changed",
    [
        ("cancel", 1, 2, DAY, AT, "9876543210"),
        ("book", 9, 2, DAY, AT, "9876543210"),
        ("book", 1, 9, DAY, AT, "9876543210"),
        ("book", 1, 2, date(2031, 1, 7), AT, "9876543210"),
        ("book", 1, 2, DAY, time(10, 30), "9876543210"),
        ("book", 1, 2, DAY, AT, "9876543211"),
    ],
)
def test_key_changes_when_any_field_changes(changed):
    assert idempotency_key("book", 1, 2, DAY, AT, "9876543210") != idempotency_key(*changed)


def test_key_rejects_an_unknown_action_and_a_bad_phone():
    with pytest.raises(ValueError):
        idempotency_key("refund", 1, 2, DAY, AT, "9876543210")
    with pytest.raises(ValueError):
        idempotency_key("book", 1, 2, DAY, AT, "12345")


def test_a_callback_key_is_one_per_phone_topic_and_day():
    from datetime import date

    from tools.keys import callback_key

    d = date(2031, 1, 6)
    same = callback_key(1, "insurance", "98765 43210", d)
    assert same == callback_key(1, "insurance", "+919876543210", d)  # however the number is said
    assert same != callback_key(1, "reports", "9876543210", d)  # another topic: another request
    assert same != callback_key(1, "insurance", "9876543210", date(2031, 1, 7))  # another day
    with pytest.raises(ValueError):
        callback_key(1, "a free-text health question", "9876543210", d)  # categories only
