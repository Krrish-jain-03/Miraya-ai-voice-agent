"""Read-only lookups for the voice tools. Returns short spoken-style text, never raw rows."""

import calendar
import re
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import asyncpg

from tools.booking import DB_TIMEOUT_S, find_appointments, find_free_slots

MAX_OFFERED = 5  # offering a long list by voice is unusable and burns Groq tokens
NEXT_FREE_SEARCH_DAYS = 7  # a closed or full day: look this far ahead for the next free day


@dataclass(frozen=True)
class Clinic:
    id: int
    name: str
    timezone: str
    services: dict[str, tuple[int, int]]  # display name -> (id, minutes)
    doctors: dict[str, tuple[int, str]]  # display name -> (id, specialty)
    offers: dict[str, tuple[str, ...]] = field(default_factory=dict)  # service -> doctor names
    hours: dict[str, str] = field(default_factory=dict)  # doctor -> "Monday to Saturday, ..."
    fees: dict[str, int | None] = field(default_factory=dict)  # service -> flat fee in rupees
    conditions: dict[str, tuple[str, ...]] = field(default_factory=dict)  # service -> conditions
    pronouns: dict[str, str] = field(default_factory=dict)  # doctor -> "she/her"
    policy_note: str = ""  # clinic rules the receptionist must state


async def load_clinic(db: asyncpg.Connection | asyncpg.Pool) -> Clinic:
    """The first clinic and its services and doctors. All of it is data, none of it is code."""
    c = await db.fetchrow(
        "SELECT id, name, timezone, policy_note FROM clinics ORDER BY id LIMIT 1",
        timeout=DB_TIMEOUT_S,
    )
    if c is None:
        raise RuntimeError("no clinic in the database; run the seed script")
    svcs = await db.fetch(
        "SELECT id, name, duration_minutes, fee_inr, conditions FROM services"
        " WHERE clinic_id = $1 ORDER BY id",
        c["id"], timeout=DB_TIMEOUT_S,
    )  # fmt: skip
    docs = await db.fetch(
        "SELECT id, name, specialty, pronouns FROM practitioners WHERE clinic_id = $1 ORDER BY id",
        c["id"], timeout=DB_TIMEOUT_S,
    )  # fmt: skip
    links = await db.fetch(
        "SELECT s.name AS service, p.name AS doctor FROM practitioner_services ps"
        " JOIN services s ON s.id = ps.service_id JOIN practitioners p ON p.id = ps.practitioner_id"
        " WHERE s.clinic_id = $1 ORDER BY p.id", c["id"], timeout=DB_TIMEOUT_S,
    )  # fmt: skip
    hours = await db.fetch(
        "SELECT p.name AS doctor, h.weekday, h.start_time, h.end_time FROM doctor_schedules h"
        " JOIN practitioners p ON p.id = h.practitioner_id WHERE p.clinic_id = $1"
        " ORDER BY p.id, h.start_time, h.weekday", c["id"], timeout=DB_TIMEOUT_S,
    )  # fmt: skip
    offers: dict[str, list[str]] = {}
    for r in links:
        offers.setdefault(r["service"], []).append(r["doctor"])
    return Clinic(
        c["id"], c["name"], c["timezone"],
        {r["name"]: (r["id"], r["duration_minutes"]) for r in svcs},
        {r["name"]: (r["id"], r["specialty"]) for r in docs},
        {k: tuple(v) for k, v in offers.items()},
        weekly_hours(hours),
        {r["name"]: r["fee_inr"] for r in svcs},
        {r["name"]: tuple(r["conditions"]) for r in svcs},
        {r["name"]: r["pronouns"] for r in docs if r["pronouns"]},
        c["policy_note"] or "",
    )  # fmt: skip


DAY_NAMES = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")


def weekly_hours(rows) -> dict[str, str]:
    """Working hours per doctor in words: "Monday to Saturday, 8:00 AM to 11:00 AM". Windows on
    the same days are joined: "Monday to Saturday, 12:00 PM to 2:00 PM and 5:00 PM to 8:00 PM"."""
    days_of: dict[str, dict[tuple, list[int]]] = {}
    for r in rows:
        key = (r["start_time"], r["end_time"])
        days_of.setdefault(r["doctor"], {}).setdefault(key, []).append(r["weekday"])
    out = {}
    for doctor, by_span in days_of.items():
        by_days: dict[tuple, list[str]] = {}
        for (start, end), days in by_span.items():
            span = f"{say_time(start)} to {say_time(end)}"
            by_days.setdefault(tuple(sorted(days)), []).append(span)
        parts = []
        for days, times in by_days.items():
            consecutive = list(days) == list(range(days[0], days[-1] + 1))
            if consecutive and len(days) > 2:
                when = f"{DAY_NAMES[days[0]]} to {DAY_NAMES[days[-1]]}"
            else:
                when = ", ".join(DAY_NAMES[d] for d in days)
            parts.append(f"{when}, {' and '.join(times)}")
        out[doctor] = "; ".join(parts)
    return out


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


TIME_HELP = "I could not understand that time. Ask the caller for it again, e.g. 10 AM or 2:30 PM."


def parse_time(text: str) -> time:
    """Accepts 10:00, 14:30, 10, 10 am, 2:30 pm. The read-back repeats it as AM/PM."""
    m = re.fullmatch(r"(\d{1,2})(?::(\d{2}))?\s*([ap])?\.?m?\.?", text.strip().lower())
    if not m:
        raise ValueError(TIME_HELP)
    hour, minute, half = int(m[1]), int(m[2] or 0), m[3]
    if half:
        hour = hour % 12 + (12 if half == "p" else 0)
    if hour > 23 or minute > 59:
        raise ValueError(TIME_HELP)
    return time(hour, minute)


def say_date(d: date) -> str:
    return f"{d:%A} {d.day} {d:%B}"


def say_time(t: datetime) -> str:
    return f"{t.hour % 12 or 12}:{t.minute:02d} {'AM' if t.hour < 12 else 'PM'}"


async def availability_text(
    db, clinic, service, day, doctor=None, now=None, at_time=None
) -> str:
    """A few evenly spaced free times, in clinic time. Raises ValueError for unusable input."""
    svc = resolve(clinic.services, service, "service")
    pid = clinic.doctors[resolve(clinic.doctors, doctor, "doctor")][0] if doctor else None
    tz = ZoneInfo(clinic.timezone)
    now = now or datetime.now(UTC)
    if day < now.astimezone(tz).date():
        raise ValueError("That date has already passed.")
    slots = await find_free_slots(db, clinic.services[svc][0], day, pid, earliest=now)
    if not slots:  # never leave the model asking for a time on a day nobody can see them
        return await nothing_free_text(db, clinic, svc, day, doctor, pid, now, tz)
    if at_time:  # answer for THIS time: samples alone make a free time look taken
        want = datetime.combine(day, parse_time(at_time), tzinfo=tz)
        who = sorted({s.practitioner_name for s in slots if s.start == want})
        when = f"{say_time(want)} on {say_date(day)}"
        if who:
            return f"Yes, {svc} at {when} is free with {', '.join(who)}."
        near = sorted(sorted(slots, key=lambda s: abs(s.start - want))[:3], key=lambda s: s.start)
        times = "; ".join(
            f"{s.practitioner_name} at {say_time(s.start.astimezone(tz))}" for s in near
        )
        return f"{svc} at {when} is not free. Nearest free times: {times}."
    return f"Free {svc} times on {say_date(day)}, for example: {samples(slots, tz)}."


async def nothing_free_text(db, clinic, svc, day, doctor, pid, now, tz) -> str:
    """The asked day has no free time: say what IS free, so the model offers it instead of
    asking for a time on that day. Other doctors that same day first (the caller keeps their
    day), then the next day with free times (a closed Sunday, a fully booked day)."""
    sid, when = clinic.services[svc][0], say_date(day)
    who = resolve(clinic.doctors, doctor, "doctor") if pid else None
    if who:
        parts = [f"{who} has no free {svc} times on {when}."]
    else:
        parts = [f"No free {svc} times on {when}."]
    if pid and (others := await find_free_slots(db, sid, day, None, earliest=now)):
        parts.append(f"Other doctors are free that day, for example: {samples(others, tz)}.")
    for ahead in range(1, NEXT_FREE_SEARCH_DAYS + 1):
        nxt = day + timedelta(ahead)
        if more := await find_free_slots(db, sid, nxt, pid, earliest=now):
            parts.append(f"The next day with free times is {say_date(nxt)}, for example: "
                         f"{samples(more, tz)}.")
            break
    else:
        parts.append(f"Nothing is free in the {NEXT_FREE_SEARCH_DAYS} days after it either.")
    return " ".join(parts) + f" Offer these; do not ask for a time on {when} unless offered."


def samples(slots, tz) -> str:
    """At most MAX_OFFERED free times, spread across the day, as spoken words."""
    picks = slots[:: max(1, len(slots) // MAX_OFFERED)][:MAX_OFFERED]
    return "; ".join(f"{s.practitioner_name} at {say_time(s.start.astimezone(tz))}" for s in picks)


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
