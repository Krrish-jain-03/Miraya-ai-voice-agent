from datetime import UTC, datetime, timedelta, timezone

import pytest

from tools.keys import E164, idempotency_key, mask_phone, normalize_phone

IST = timezone(timedelta(hours=5, minutes=30))
T = datetime(2030, 1, 7, 9, 0, tzinfo=IST)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("9876543210", "+919876543210"),
        ("98765 43210", "+919876543210"),
        ("+91 98765-43210", "+919876543210"),
        ("09876543210", "+919876543210"),
        ("919876543210", "+919876543210"),
        ("0091 98765 43210", "+919876543210"),
        ("+1 (415) 555-2671", "+14155552671"),
    ],
)
def test_normalize_phone_accepts_common_spoken_formats(raw, expected):
    result = normalize_phone(raw)
    assert result == expected
    assert E164.match(result)  # always satisfies the database CHECK constraint


@pytest.mark.parametrize(
    "raw", ["", "12345", "5876543210", "98765432101", "abc", "+0123456789", "+91 98765"]
)
def test_normalize_phone_rejects_bad_numbers_without_echoing_them(raw):
    with pytest.raises(ValueError) as err:
        normalize_phone(raw)
    assert raw not in str(err.value) or raw == ""  # privacy: input never in the message


def test_mask_phone_keeps_only_last_four():
    assert mask_phone("+919876543210") == "******3210"


def test_key_is_deterministic_64_hex():
    a = idempotency_key("book", 1, 2, 3, T, "9876543210")
    assert a == idempotency_key("book", 1, 2, 3, T, "9876543210")
    assert len(a) == 64 and int(a, 16) >= 0


def test_key_ignores_phone_format_and_timezone_spelling():
    base = idempotency_key("book", 1, 2, 3, T, "9876543210")
    assert base == idempotency_key("book", 1, 2, 3, T, "+91 98765 43210")
    assert base == idempotency_key("book", 1, 2, 3, T.astimezone(UTC), "9876543210")


@pytest.mark.parametrize(
    "changed",
    [
        ("cancel", 1, 2, 3, T, "9876543210"),
        ("book", 9, 2, 3, T, "9876543210"),
        ("book", 1, 9, 3, T, "9876543210"),
        ("book", 1, 2, 9, T, "9876543210"),
        ("book", 1, 2, 3, T + timedelta(minutes=5), "9876543210"),
        ("book", 1, 2, 3, T, "9876543211"),
    ],
)
def test_key_changes_when_any_field_changes(changed):
    assert idempotency_key("book", 1, 2, 3, T, "9876543210") != idempotency_key(*changed)


def test_key_rejects_naive_datetime_and_unknown_action():
    with pytest.raises(ValueError):
        idempotency_key("book", 1, 2, 3, datetime(2030, 1, 7, 9, 0), "9876543210")
    with pytest.raises(ValueError):
        idempotency_key("refund", 1, 2, 3, T, "9876543210")
