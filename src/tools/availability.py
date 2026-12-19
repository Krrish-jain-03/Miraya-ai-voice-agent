"""Slot search and the reasons behind "no". Every unavailable answer carries a reason code and
the nearest valid alternatives, never a bare empty list. All dates and times are clinic-local."""

import asyncio
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import asyncpg

from tools.clinic import (
    DB_TIMEOUT_S,
    SLOT_MINUTES,
    Clinic,
    Doctor,
    say_date,
    say_time,
)

MAX_OFFERED = 5  # a long list by voice is unusable and burns Groq tokens
SEARCH_DAYS = 7  # a closed or full day: look this far ahead for the next free day

# Free slots: every 15-minute start inside a doctor's shift, minus leave, minus booked rows.
FREE_SLOTS_SQL = """
WITH win AS (
    SELECT d.id AS doctor_id, d.name, d.specialty, s.start_time, s.end_time
    FROM doctors d JOIN doctor_schedules s ON s.doctor_id = d.id
    WHERE d.clinic_id = $1 AND s.weekday = EXTRACT(ISODOW FROM $2::date)::int - 1
      AND ($3::text IS NULL OR d.specialty = $3) AND ($4::bigint IS NULL OR d.id = $4)
), slots AS (
    SELECT w.doctor_id, w.name, w.specialty, g.t::time AS slot_start
    FROM win w, generate_series($2::date + w.start_time,
                                $2::date + w.end_time - make_interval(mins => $6),
                                make_interval(mins => $6)) AS g(t)
)
SELECT doctor_id, name, specialty, slot_start FROM slots s
WHERE ($5::time IS NULL OR s.slot_start >= $5)
  AND NOT EXISTS (
      SELECT 1 FROM schedule_exceptions e
      WHERE e.clinic_id = $1 AND e.exception_date = $2
        AND (e.doctor_id IS NULL OR e.doctor_id = s.doctor_id)
        AND (e.start_time IS NULL OR (s.slot_start >= e.start_time AND s.slot_start < e.end_time)))
  AND NOT EXISTS (
      SELECT 1 FROM appointments a
      WHERE a.doctor_id = s.doctor_id AND a.appointment_date = $2
        AND a.slot_start = s.slot_start AND a.status = 'booked')
ORDER BY slot_start, name
"""
SHIFTS_SQL = """
SELECT d.id AS doctor_id, d.name, d.specialty, s.start_time, s.end_time
FROM doctors d JOIN doctor_schedules s ON s.doctor_id = d.id
WHERE d.clinic_id = $1 AND s.weekday = EXTRACT(ISODOW FROM $2::date)::int - 1
ORDER BY s.start_time, d.name
"""
EXCEPTIONS_SQL = """
SELECT doctor_id, start_time, end_time, reason FROM schedule_exceptions
WHERE clinic_id = $1 AND exception_date = $2
"""


@dataclass(frozen=True)
class Slot:
    doctor_id: int
    doctor: str
    specialty: str
    day: date
    start: time


@dataclass(frozen=True)
class Availability:
    """The answer to "can I have this?". code is "available" or a reason code."""

    code: str
    day: date
    detail: str = ""  # facts the agent may speak: when the doctor works, why it is closed
    slots: tuple[Slot, ...] = ()  # free times that match the request (when code is "available")
    alternatives: tuple[Slot, ...] = ()  # nearest valid options when it is not

    @property
    def ok(self) -> bool:
        return self.code == "available"

    def text(self) -> str:
        """What the model reads. The reason code comes first, then facts, then options."""
        out = [f"Result: {self.code}."]
        if self.detail:
            out.append(self.detail)
        shown = self.slots if self.ok else self.alternatives
        if shown:
            label = "Free times" if self.ok else "Nearest options"
            out.append(f"{label}: {spoken_slots(shown, asked=self.day)}.")
        if not self.ok:
            out.append("Offer these; do not ask for a time that is not available.")
        return " ".join(out)


def spoken_slots(slots, limit: int = MAX_OFFERED, asked: date | None = None) -> str:
    """At most `limit` slots spread across the list, as words. A day other than the
    one asked for is named (D-083), else "10 am" on another day sounds like the refused one."""
    picks = slots[:: max(1, len(slots) // limit)][:limit]
    first = asked or picks[0].day
    return "; ".join(
        f"{s.doctor} at {say_time(s.start)}" + (f" on {say_date(s.day)}" if s.day != first else "")
        for s in picks
    )


def local_now(clinic: Clinic, now: datetime | None = None) -> datetime:
    """"Now" in the clinic's zone (IST). Every today/past/lead check goes through this."""
    return (now or datetime.now(UTC)).astimezone(ZoneInfo(clinic.timezone))


def window_problem(clinic: Clinic, day: date, start: time | None, now: datetime | None):
    """A reason code if the day or slot is past, too soon or too far ahead; else None."""
    here = local_now(clinic, now)
    if day < here.date():
        return "date_in_past"
    if day > here.date() + timedelta(days=clinic.window_days):
        return "beyond_booking_window"
    if start is not None:
        slot = datetime.combine(day, start)
        if slot < here.replace(tzinfo=None):
            return "date_in_past"
        if slot < here.replace(tzinfo=None) + timedelta(minutes=clinic.min_lead_minutes):
            return "slot_too_soon"
    return None


async def free_slots(
    db, clinic: Clinic, day: date, specialty: str | None = None, doctor_id: int | None = None,
    now: datetime | None = None,
) -> list[Slot]:  # fmt: skip
    """Free slots on `day`, soonest first, never earlier than now plus the minimum lead time."""
    here = local_now(clinic, now)
    earliest = None
    if day == here.date():
        earliest = (here + timedelta(minutes=clinic.min_lead_minutes)).time()
    elif day < here.date():
        return []
    rows = await db.fetch(
        FREE_SLOTS_SQL, clinic.id, day, specialty, doctor_id, earliest, SLOT_MINUTES,
        timeout=DB_TIMEOUT_S,
    )  # fmt: skip
    return [Slot(r["doctor_id"], r["name"], r["specialty"], day, r["slot_start"]) for r in rows]


async def _next_free(db, clinic, day, specialty, doctor_id, now) -> tuple[Slot, ...]:
    """The first free slots on the nearest following day that has any (within the window)."""
    last = local_now(clinic, now).date() + timedelta(days=clinic.window_days)
    for ahead in range(1, SEARCH_DAYS + 1):
        nxt = day + timedelta(days=ahead)
        if nxt > last:
            break
        if found := await free_slots(db, clinic, nxt, specialty, doctor_id, now):
            return tuple(found[:MAX_OFFERED])
    return ()


def _nearest(slots: list[Slot], want: time, n: int = 3) -> tuple[Slot, ...]:
    """Up to n options on BOTH sides of the wanted time: a caller asking for 3 PM in the break
    hears the last slot before it and the first ones after it, not three slots all before."""

    def gap(s: Slot) -> int:
        return (s.start.hour - want.hour) * 60 + s.start.minute - want.minute

    later = sorted((s for s in slots if gap(s) >= 0), key=lambda s: (gap(s), s.doctor))
    earlier = sorted((s for s in slots if gap(s) < 0), key=lambda s: (-gap(s), s.doctor))
    pick = later[: n - 1] + earlier[:1]  # two after, one before
    pick += [s for s in later[n - 1 :] + earlier[1:] if len(pick) < n][: n - len(pick)]
    return tuple(sorted(pick[:n], key=lambda s: (s.start, s.doctor)))


def _covers(start: time, end: time, t: time) -> bool:
    return start <= t and (datetime.combine(date.min, t) + timedelta(minutes=SLOT_MINUTES)
                           <= datetime.combine(date.min, end))  # fmt: skip


def _on_leave(exceptions, doctor_id: int, t: time | None) -> str | None:
    """Why this doctor is off at `t` (None = the whole day): the clinic's holiday or their leave.
    Pass doctor_id=-1 to ask only about clinic-wide closures."""
    for e in exceptions:
        if e["doctor_id"] not in (None, doctor_id):
            continue
        if e["start_time"] is None or (t is not None and e["start_time"] <= t < e["end_time"]):
            return e["reason"]
    return None


async def _together(db, *calls):
    """Run independent queries at once on a Pool (one connection each). A single Connection, as
    inside a booking transaction, can run only one at a time, so there they run in order."""
    if isinstance(db, asyncpg.Pool):
        return await asyncio.gather(*calls)
    return [await call for call in calls]


async def diagnose(
    db, clinic: Clinic, day: date, at_time: time | None = None, specialty: str | None = None,
    doctor: Doctor | None = None, now: datetime | None = None,
) -> Availability:  # fmt: skip
    """Can the caller have this day (and time, specialty, doctor)? Always says why not."""
    if doctor is not None:
        specialty = doctor.specialty
    if problem := window_problem(clinic, day, at_time, now):
        detail = {
            "date_in_past": "That date or time has already passed.",
            "slot_too_soon": f"Bookings need at least {clinic.min_lead_minutes} minutes' notice.",
            "beyond_booking_window": f"Bookings open up to {clinic.window_days} days ahead.",
        }[problem]
        alts = await _soonest(db, clinic, day, specialty, doctor, now, problem)
        return Availability(problem, day, detail, alternatives=alts)
    scope_id = doctor.id if doctor else None
    # One round trip, not three (0.21 s each to Neon, D-040): the three queries are independent.
    shifts, exceptions, free = await _together(
        db,
        db.fetch(SHIFTS_SQL, clinic.id, day, timeout=DB_TIMEOUT_S),
        db.fetch(EXCEPTIONS_SQL, clinic.id, day, timeout=DB_TIMEOUT_S),
        free_slots(db, clinic, day, specialty, scope_id, now),
    )
    if not shifts:
        code = "closed_sunday" if day.weekday() == 6 else "closed_weekday"
        alts = await _next_free(db, clinic, day, specialty, scope_id, now)
        return Availability(code, day, f"The clinic is closed on {say_date(day)}.",
                            alternatives=alts)  # fmt: skip
    scope = [s for s in shifts if (specialty is None or s["specialty"] == specialty)
             and (scope_id is None or s["doctor_id"] == scope_id)]  # fmt: skip
    off = _on_leave(exceptions, -1, at_time)  # the whole clinic is closed (a holiday)
    if off is None and scope:  # or every doctor who could see this caller is on leave
        reasons = [_on_leave(exceptions, s["doctor_id"], at_time) for s in scope]
        off = reasons[0] if all(reasons) else None
    if off:
        alts = await _others_or_next(db, clinic, day, specialty, scope_id, at_time, now)
        return Availability("clinic_holiday_or_doctor_leave", day,
                            f"Not available on {say_date(day)}: {off}.",
                            alternatives=alts)  # fmt: skip
    if not scope:  # open day, but this specialty or doctor does not work on it
        return await _not_in_shift(db, clinic, day, at_time, specialty, doctor, shifts, now)
    if at_time is None:
        if free:
            return Availability("available", day, slots=tuple(free))
        alts = await _next_free(db, clinic, day, specialty, scope_id, now)
        return Availability("fully_booked", day, f"No free times left on {say_date(day)}.",
                            alternatives=alts)  # fmt: skip
    return await _diagnose_time(db, clinic, day, at_time, specialty, doctor, shifts,
                                exceptions, free, now)  # fmt: skip


async def _soonest(db, clinic, day, specialty, doctor, now, problem) -> tuple[Slot, ...]:
    """For a past date: the soonest future slots. For a too-far date: none (nothing is open)."""
    if problem == "beyond_booking_window":
        return ()
    here = local_now(clinic, now).date()
    start = max(day, here)
    todays = await free_slots(db, clinic, start, specialty, doctor.id if doctor else None, now)
    return tuple(todays[:MAX_OFFERED]) or await _next_free(
        db, clinic, start, specialty, doctor.id if doctor else None, now
    )


async def _others_or_next(db, clinic, day, specialty, scope_id, at_time, now):
    others = await free_slots(db, clinic, day, specialty, None, now)
    others = [s for s in others if scope_id is None or s.doctor_id != scope_id]
    if others:
        return _nearest(others, at_time or time(12), 3)
    return await _next_free(db, clinic, day, specialty, scope_id, now)


async def _diagnose_time(db, clinic, day, t, specialty, doctor, shifts, exceptions, free, now):
    """A specific time on an open day: pin down which rule it breaks."""
    scope_id = doctor.id if doctor else None
    if t.minute % SLOT_MINUTES or t.second:
        near = free
        return Availability(
            "not_on_15_minute_grid", day,
            f"Appointments start on the quarter hour: {say_time(t)} is not a start time.",
            alternatives=_nearest(near, t) if near else await _next_free(
                db, clinic, day, specialty, scope_id, now),
        )  # fmt: skip
    first, last = min(s["start_time"] for s in shifts), max(s["end_time"] for s in shifts)
    if not _covers(first, last, t):
        near = free
        return Availability(
            "outside_clinic_hours", day,
            f"The clinic sees patients from {say_time(first)} to {say_time(last)}.",
            alternatives=_nearest(near, t) if near else await _next_free(
                db, clinic, day, specialty, scope_id, now),
        )  # fmt: skip
    working = [s for s in shifts if _covers(s["start_time"], s["end_time"], t)]
    if not working:  # inside the clinic's day, but nobody is in: the break between shifts
        before = max(s["end_time"] for s in shifts if s["end_time"] <= t)
        after = min(s["start_time"] for s in shifts if s["start_time"] > t)
        near = free
        return Availability(
            f"lunch_break_{before.hour}_to_{after.hour}", day,
            f"The clinic is on a break from {say_time(before)} to {say_time(after)}.",
            alternatives=_nearest(near, t) if near else (),
        )  # fmt: skip
    mine = [s for s in working if (specialty is None or s["specialty"] == specialty)
            and (scope_id is None or s["doctor_id"] == scope_id)]  # fmt: skip
    if not mine:
        return await _not_in_shift(db, clinic, day, t, specialty, doctor, shifts, now)
    free_now = [s for s in free if s.start == t]  # fmt: skip
    if free_now:
        return Availability("available", day, slots=tuple(free_now))
    if all(_on_leave(exceptions, s["doctor_id"], t) for s in mine):
        alts = await _others_or_next(db, clinic, day, specialty, scope_id, t, now)
        return Availability("clinic_holiday_or_doctor_leave", day,
                            "The doctor is not available at that time.",
                            alternatives=alts)  # fmt: skip
    near = await free_slots(db, clinic, day, specialty, None, now)
    near = [s for s in near if specialty is None or s.specialty == specialty]
    alts = _nearest(near, t) if near else await _next_free(
        db, clinic, day, specialty, None, now)
    return Availability("slot_already_booked", day, f"{say_time(t)} is already booked.",
                        alternatives=alts)  # fmt: skip


async def _not_in_shift(db, clinic, day, t, specialty, doctor, shifts, now):
    """Someone is in at `t`, but not this doctor or not this specialty."""
    near = await free_slots(db, clinic, day, specialty, None, now)
    t = t or time(12)
    if doctor is not None:  # the asked doctor is off shift: a colleague at that time, or them later
        mates = [s for s in near if s.start == t and s.doctor_id != doctor.id]
        own = [s for s in near if s.doctor_id == doctor.id]
        later = _nearest(own, t, 2) or await _next_free(db, clinic, day, specialty, doctor.id, now)
        alts = tuple(mates) + later
        works = "; ".join(f"{say_time(s['start_time'])} to {say_time(s['end_time'])}"
                          for s in shifts if s["doctor_id"] == doctor.id)  # fmt: skip
        detail = (f"{doctor.name} works {works} on {say_date(day)}, not at {say_time(t)}."
                  if works else f"{doctor.name} does not work on {say_date(day)}.")
        return Availability("doctor_not_in_shift", day, detail, alternatives=alts)
    work = "; ".join(f"{say_time(s['start_time'])} to {say_time(s['end_time'])}"
                     for s in shifts if s["specialty"] == specialty)  # fmt: skip
    detail = f"{specialty} consultations run {work}, not at {say_time(t)}."
    alts = _nearest(near, t) if near else await _next_free(db, clinic, day, specialty, None, now)
    return Availability("service_unavailable_in_shift", day, detail, alternatives=alts)
