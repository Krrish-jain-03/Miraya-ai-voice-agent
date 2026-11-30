"""Pure helpers: phone normalization, phone masking, idempotency keys. No I/O, easy to test."""

import hashlib
import re
from datetime import UTC, datetime

E164 = re.compile(r"^\+[1-9][0-9]{7,14}$")  # same rule as the appointments CHECK constraint
ACTIONS = ("book", "cancel", "reschedule")  # same list as the idempotency_keys CHECK constraint
DEFAULT_COUNTRY = "+91"


def normalize_phone(raw: str) -> str:
    """Return E.164 or raise ValueError. Bare Indian mobiles (10 digits, start 6-9) get +91.

    The error message never contains the input, so a bad number cannot leak into logs.
    """
    s = re.sub(r"[\s\-().]", "", raw or "")
    if s.startswith("00"):  # international dialing prefix
        s = "+" + s[2:]
    if not s.startswith("+"):
        if re.fullmatch(r"[6-9]\d{9}", s):
            s = DEFAULT_COUNTRY + s
        elif re.fullmatch(r"0[6-9]\d{9}", s):  # trunk prefix 0
            s = DEFAULT_COUNTRY + s[1:]
        elif re.fullmatch(r"91[6-9]\d{9}", s):  # country code without the plus
            s = "+" + s
    if not E164.match(s):
        raise ValueError("not a valid phone number")
    return s


def mask_phone(phone: str) -> str:
    """'******1234' style masking for logs (DPDP Act). Never log a full number."""
    return "******" + phone[-4:]


def idempotency_key(
    action: str,
    clinic_id: int,
    practitioner_id: int,
    service_id: int,
    start_time: datetime,
    phone: str,
) -> str:
    """Same request in, same key out. The LLM never builds this; code does."""
    if action not in ACTIONS:
        raise ValueError(f"unknown action: {action!r}")
    if start_time.tzinfo is None:
        raise ValueError("start_time must be timezone-aware")
    parts = [
        action,
        str(clinic_id),
        str(practitioner_id),
        str(service_id),
        start_time.astimezone(UTC).isoformat(),  # same instant in any timezone -> same key
        normalize_phone(phone),  # "98765 43210" and "+919876543210" -> same key
    ]
    return hashlib.sha256("|".join(parts).encode()).hexdigest()
