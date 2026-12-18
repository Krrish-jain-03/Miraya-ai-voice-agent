"""Pure helpers: phone normalization, phone masking, idempotency keys. No I/O, easy to test."""

import hashlib
import re
from datetime import date, time

PHONE = re.compile(r"^\+91[6-9][0-9]{9}$")  # same rule as the patients CHECK constraint
ACTIONS = ("book", "cancel", "reschedule")
CODE_PREFIX = "MRC-"


def normalize_phone(raw: str) -> str:
    """Return +91XXXXXXXXXX or raise ValueError.

    Handles spaces and dashes, a leading 0, a missing +91 and a bare 91. The error message never
    contains the input, so a bad number cannot leak into logs.
    """
    s = re.sub(r"[\s\-().]", "", raw or "")
    if s.startswith("00"):  # international dialing prefix
        s = "+" + s[2:]
    if not s.startswith("+"):
        if re.fullmatch(r"[6-9]\d{9}", s):
            s = "+91" + s
        elif re.fullmatch(r"0[6-9]\d{9}", s):  # trunk prefix 0
            s = "+91" + s[1:]
        elif re.fullmatch(r"91[6-9]\d{9}", s):  # country code without the plus
            s = "+" + s
    if not PHONE.match(s):
        raise ValueError("not a valid phone number")
    return s


def normalize_booking_code(raw: str) -> str:
    """"MRC-4821", "mrc 4821", "M R C 4 8 2 1" and "4821" all mean MRC-4821."""
    digits = re.sub(r"\D", "", raw or "")
    if len(digits) != 4:
        raise ValueError("not a valid booking code")
    return f"{CODE_PREFIX}{digits}"


def mask_phone(phone: str) -> str:
    """'******1234' style masking for logs (DPDP Act). Never log a full number."""
    return "******" + phone[-4:]


def idempotency_key(
    action: str,
    clinic_id: int,
    doctor_id: int,
    day: date,
    start: time,
    phone: str,
) -> str:
    """Same request in, same key out. The LLM never builds this; code does."""
    if action not in ACTIONS:
        raise ValueError(f"unknown action: {action!r}")
    parts = [
        action,
        str(clinic_id),
        str(doctor_id),
        day.isoformat(),
        start.strftime("%H:%M"),
        normalize_phone(phone),  # "98765 43210" and "+919876543210" -> same key
    ]
    return hashlib.sha256("|".join(parts).encode()).hexdigest()


CALLBACK_TOPICS = ("insurance", "reports", "billing", "medical question", "other")


def callback_key(clinic_id: int, topic: str, phone: str, day: date) -> str:
    """One callback request per phone, topic and clinic-local day: asking twice, or a retry after
    an unknown outcome, finds the first request instead of queueing a second call (D-081)."""
    if topic not in CALLBACK_TOPICS:
        raise ValueError(f"unknown topic: {topic!r}")
    parts = ["callback", str(clinic_id), topic, day.isoformat(), normalize_phone(phone)]
    return hashlib.sha256("|".join(parts).encode()).hexdigest()
