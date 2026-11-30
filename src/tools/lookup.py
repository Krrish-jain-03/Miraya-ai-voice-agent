"""Read-only lookups for the voice tools. Returns short spoken-style text, never raw rows."""

import calendar
import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import asyncpg

from tools.booking import DB_TIMEOUT_S, find_appointments, find_free_slots

MAX_OFFERED = 5  # offering a long list by voice is unusable and burns Groq tokens


@dataclass(frozen=True)
class Clinic:
    id: int
    name: str
    timezone: str
    services: dict[str, tuple[int, int]]  # display name -> (id, minutes)
    doctors: dict[str, tuple[int, str]]  # display name -> (id, specialty)


async def load_clinic(db: asyncpg.Connection | asyncpg.Pool) -> Clinic:
    """The first clinic and its services and doctors. All of it is data, none of it is code."""
    c = await db.fetchrow(
        "SELECT id, name, timezone FROM clinics ORDER BY id LIMIT 1", timeout=DB_TIMEOUT_S
    )
    if c is None:
        raise RuntimeError("no clinic in the database; run the seed script")
    svcs = await db.fetch(
        "SELECT id, name, duration_minutes FROM services WHERE clinic_id = $1 ORDER BY id",
        c["id"], timeout=DB_TIMEOUT_S,
    )  # fmt: skip
    docs = await db.fetch(
        "SELECT id, name, specialty FROM practitioners WHERE clinic_id = $1 ORDER BY id",
        c["id"], timeout=DB_TIMEOUT_S,
    )  # fmt: skip
    return Clinic(
        c["id"], c["name"], c["timezone"],
        {r["name"]: (r["id"], r["duration_minutes"]) for r in svcs},
        {r["name"]: (r["id"], r["specialty"]) for r in docs},
    )  # fmt: skip


def resolve(options: dict, name: str, kind: str) -> str:
    """Display name for what the caller said: exact (any case), else the one name containing it."""
    wanted = name.strip().lower()
    hits = [k for k in options if k.lower() == wanted]
    hits = hits or [k for k in options if wanted and wanted in k.lower()]
    if len(hits) != 1:
        raise ValueError(f"No single {kind} matches '{name}'. Valid {kind}s: {', '.join(options)}.")
    return hits[0]


WEEKDAYS = {n.lower(): i for i in range(7) for n in (calendar.day_name[i], calendar.day_abbr[i])}
MONTHS = {
    n.lower(): i for i in range(1, 13) for n in (calendar.month_name[i], calendar.month_abbr[i])
}
FILLER_WORDS = {"on", "the", "this", "next", "coming", "of"}
DAY_HELP = "I could not understand that day. Ask which day, e.g. Monday, tomorrow or the 15th."


def _upcoming(today: date, day_of_month: int, month: int | None = None) -> date:
    """The first date on or after today with this day of month (and month, if given)."""
    for i in range(36):
        year, m = divmod(today.year * 12 + today.month - 1 + i, 12)
        try:
            d = date(year, m + 1, day_of_month)
        except ValueError:  # e.g. the 31st in a 30-day month: try later months
            continue
        if d >= today and month in (None, m + 1):
            return d
    raise ValueError(DAY_HELP)


def parse_day(text: str, today: date) -> date:
    """Resolve what the caller said against today (clinic time): code does the calendar.

    Understands 2026-12-15, today, tomorrow, monday, the 15th, 15 december, dec 15th.
    """
    words = [w for w in re.sub(r"[,.]", " ", text.lower()).split() if w not in FILLER_WORDS]
    phrase = " ".join(words)
    try:
        return date.fromisoformat(phrase)
    except ValueError:
        pass
    offsets = {"today": 0, "tomorrow": 1, "day after tomorrow": 2}
    if phrase in offsets:
        return today + timedelta(offsets[phrase])
    if len(words) == 1 and words[0] in WEEKDAYS:  # today counts if it is that weekday
        return today + timedelta((WEEKDAYS[words[0]] - today.weekday()) % 7)
    ordinal = re.compile(r"\d{1,2}(st|nd|rd|th)?")
    numbers = [int(re.sub(r"\D", "", w)) for w in words if ordinal.fullmatch(w)]
    month = next((MONTHS[w] for w in words if w in MONTHS), None)
    if len(numbers) == 1 and len(words) == 1 + (month is not None):
        return _upcoming(today, numbers[0], month)
    raise ValueError(DAY_HELP)


def say_date(d: date) -> str:
    return f"{d:%A} {d.day} {d:%B}"


def say_time(t: datetime) -> str:
    return f"{t.hour % 12 or 12}:{t.minute:02d} {'AM' if t.hour < 12 else 'PM'}"


async def availability_text(db, clinic, service, day, doctor=None, now=None) -> str:
    """A few evenly spaced free times, in clinic time. Raises ValueError for unusable input."""
    svc = resolve(clinic.services, service, "service")
    pid = clinic.doctors[resolve(clinic.doctors, doctor, "doctor")][0] if doctor else None
    tz = ZoneInfo(clinic.timezone)
    now = now or datetime.now(UTC)
    if day < now.astimezone(tz).date():
        raise ValueError("That date has already passed.")
    slots = await find_free_slots(db, clinic.services[svc][0], day, pid, earliest=now)
    if not slots:
        return f"No free {svc} times on {say_date(day)}."
    picks = slots[:: max(1, len(slots) // MAX_OFFERED)][:MAX_OFFERED]  # spread across the day
    times = "; ".join(f"{s.practitioner_name} at {say_time(s.start.astimezone(tz))}" for s in picks)
    return f"Free {svc} times on {say_date(day)}, for example: {times}."


async def appointments_text(db, clinic, phone, day) -> str:
    """This phone's booked appointments on `day`. Unknown phone and none look identical."""
    tz = ZoneInfo(clinic.timezone)
    found = await find_appointments(db, phone, day)
    if not found:
        return f"No booked appointments found for that number on {say_date(day)}."
    return "; ".join(
        f"{a.service} with {a.practitioner_name} at {say_time(a.start.astimezone(tz))} (id {a.id})"
        for a in found
    )
