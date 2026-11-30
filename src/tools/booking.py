"""Booking service layer: plain async functions over asyncpg. No LiveKit imports on purpose."""

from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Literal
from zoneinfo import ZoneInfo

import asyncpg

from tools.keys import idempotency_key, normalize_phone

SLOT_STEP_MINUTES = 5  # D-010: a 5-minute grid fits 15, 20 and 30 minute services
DB_TIMEOUT_S = 3.0  # per-query timeout; asyncpg cancels the query on the server too

# Free slots = every grid start inside a working window, where the service fits, minus overlaps.
# weekday: ISODOW is 1=Monday, our schema uses 0=Monday. date + time -> local timestamp, then
# AT TIME ZONE pins it to the clinic's zone (so 08:00 means 08:00 in Kolkata, not in UTC).
FREE_SLOTS_SQL = """
WITH svc AS (
    SELECT s.duration_minutes AS dur, c.timezone AS tz
    FROM services s JOIN clinics c ON c.id = s.clinic_id
    WHERE s.id = $1
), windows AS (
    SELECT p.id AS pid, p.name, svc.dur,
           ($2::date + h.start_time) AT TIME ZONE svc.tz AS w_start,
           ($2::date + h.end_time) AT TIME ZONE svc.tz AS w_end
    FROM svc
    JOIN practitioner_services ps ON ps.service_id = $1
    JOIN practitioners p ON p.id = ps.practitioner_id
    JOIN practitioner_hours h ON h.practitioner_id = p.id
         AND h.weekday = EXTRACT(ISODOW FROM $2::date)::int - 1
    WHERE $3::bigint IS NULL OR p.id = $3
), candidates AS (
    SELECT w.pid, w.name, g.t AS slot_start, g.t + make_interval(mins => w.dur) AS slot_end
    FROM windows w,
         generate_series(w.w_start, w.w_end - make_interval(mins => w.dur),
                         make_interval(mins => $5)) AS g(t)
)
SELECT pid, name, slot_start, slot_end FROM candidates c
WHERE slot_start >= $4
  AND ($7::boolean OR NOT EXISTS (
      SELECT 1 FROM appointments a
      WHERE a.practitioner_id = c.pid AND a.status = 'booked'
        AND tstzrange(a.start_time, a.end_time) && tstzrange(c.slot_start, c.slot_end)))
ORDER BY slot_start, name
LIMIT $6
"""


@dataclass(frozen=True)
class Slot:
    practitioner_id: int
    practitioner_name: str
    start: datetime  # timezone-aware (UTC); convert to clinic time only when speaking
    end: datetime


async def find_free_slots(
    db: asyncpg.Connection | asyncpg.Pool,
    service_id: int,
    day: date,
    practitioner_id: int | None = None,
    earliest: datetime | None = None,
    limit: int | None = None,
    include_booked: bool = False,
) -> list[Slot]:
    """Free slots on `day` (a date in the clinic's own time zone), soonest first.

    include_booked=True returns every valid slot even if taken: used to tell "not a real slot"
    apart from "real slot, someone else has it".
    Raises asyncio.TimeoutError if the query exceeds DB_TIMEOUT_S; callers must say so plainly.
    """
    rows = await db.fetch(
        FREE_SLOTS_SQL,
        service_id,
        day,
        practitioner_id,
        earliest or datetime.now(UTC),
        SLOT_STEP_MINUTES,
        limit,
        include_booked,
        timeout=DB_TIMEOUT_S,
    )
    return [Slot(r["pid"], r["name"], r["slot_start"], r["slot_end"]) for r in rows]


SERVICE_INFO_SQL = (
    "SELECT c.id AS clinic_id, c.timezone FROM services s JOIN clinics c ON c.id = s.clinic_id"
    " WHERE s.id = $1"
)
INSERT_APPT_SQL = (
    "INSERT INTO appointments (practitioner_id, service_id, patient_name, patient_phone,"
    " start_time, end_time) VALUES ($1, $2, $3, $4, $5, $6) RETURNING id"
)
# Only a key whose appointment is still 'booked' counts as "already done". A key left behind by
# a cancelled appointment is stale; honoring it would confirm a booking that does not exist.
LIVE_KEY_SQL = (
    "SELECT k.appointment_id FROM idempotency_keys k"
    " JOIN appointments a ON a.id = k.appointment_id"
    " WHERE k.key = $1 AND a.status = 'booked'"
)
# A stale key is re-pointed at the new appointment. This can never overwrite a live key: the
# exclusion constraint rejects the new appointment first if the old one is still booked.
INSERT_KEY_SQL = (
    "INSERT INTO idempotency_keys (key, action, appointment_id) VALUES ($1, $2, $3)"
    " ON CONFLICT (key) DO UPDATE SET appointment_id = EXCLUDED.appointment_id,"
    " created_at = now()"
)


@dataclass(frozen=True)
class BookResult:
    status: Literal["booked", "invalid", "slot_taken", "error"]
    appointment_id: int | None = None
    reason: str | None = None  # a code for the tool layer, never free text from user input
    alternatives: tuple[Slot, ...] = ()  # filled for slot_taken
    replayed: bool = False  # True when a retry found the original booking


async def _nearest_free(conn, service_id, day, start, now, n=3) -> tuple[Slot, ...]:
    """The n free slots closest in time to `start` on that day, any practitioner, in time order."""
    free = await find_free_slots(conn, service_id, day, earliest=now)
    nearest = sorted(free, key=lambda s: abs(s.start - start))[:n]
    return tuple(sorted(nearest, key=lambda s: s.start))


async def book(
    conn: asyncpg.Connection,
    service_id: int,
    practitioner_id: int,
    start: datetime,
    patient_name: str,
    phone: str,
    now: datetime | None = None,
) -> BookResult:
    """Book a slot. Never raises for database trouble: it returns status="error" instead.

    On "error" the outcome is UNKNOWN (the commit may have happened). The caller must say so
    plainly and may retry only the identical request: it derives the identical key, so a retry
    either finds the committed booking (replayed=True) or books once. It can never double-book.
    """
    try:
        return await _book(conn, service_id, practitioner_id, start, patient_name, phone, now)
    except TimeoutError:
        return BookResult("error", reason="timeout")
    except (OSError, asyncpg.PostgresError, asyncpg.InterfaceError):
        return BookResult("error", reason="db_error")


async def _book(
    conn: asyncpg.Connection,
    service_id: int,
    practitioner_id: int,
    start: datetime,
    patient_name: str,
    phone: str,
    now: datetime | None = None,
) -> BookResult:
    """Validate, then insert the appointment and its idempotency key in ONE transaction.

    Raises on database trouble; `book` is the public wrapper that turns that into a result.
    The end time is computed by the database from the service duration, never supplied by
    the caller, so the LLM cannot invent a length.
    """
    try:
        phone = normalize_phone(phone)
    except ValueError:
        return BookResult("invalid", reason="bad_phone")
    if not patient_name.strip():
        return BookResult("invalid", reason="missing_name")
    if start.tzinfo is None:
        return BookResult("invalid", reason="bad_time")
    info = await conn.fetchrow(SERVICE_INFO_SQL, service_id, timeout=DB_TIMEOUT_S)
    if info is None:
        return BookResult("invalid", reason="unknown_service")
    # The same query that powers check_availability is the single source of truth for validity:
    # on the grid, inside a shift, long enough for the service, offered by this practitioner.
    day = start.astimezone(ZoneInfo(info["timezone"])).date()
    valid = await find_free_slots(
        conn, service_id, day, practitioner_id, earliest=now, include_booked=True
    )
    slot = next((s for s in valid if s.start == start), None)
    if slot is None:
        return BookResult("invalid", reason="not_a_valid_slot")
    key = idempotency_key("book", info["clinic_id"], practitioner_id, service_id, start, phone)
    live = await conn.fetchval(LIVE_KEY_SQL, key, timeout=DB_TIMEOUT_S)
    if live is not None:  # a retry of a request that already succeeded
        return BookResult("booked", live, replayed=True)
    try:
        async with conn.transaction():  # both inserts commit together or not at all
            appt_id = await conn.fetchval(
                INSERT_APPT_SQL, practitioner_id, service_id, patient_name.strip(), phone,
                slot.start, slot.end, timeout=DB_TIMEOUT_S,
            )  # fmt: skip
            await conn.execute(INSERT_KEY_SQL, key, "book", appt_id, timeout=DB_TIMEOUT_S)
    except asyncpg.ExclusionViolationError:
        # Someone holds the slot. If it was an identical concurrent request, its key is now
        # committed (the constraint waited for that commit), so report their booking, not a clash.
        live = await conn.fetchval(LIVE_KEY_SQL, key, timeout=DB_TIMEOUT_S)
        if live is not None:
            return BookResult("booked", live, replayed=True)
        alts = await _nearest_free(conn, service_id, day, start, now)
        return BookResult("slot_taken", reason="slot_taken", alternatives=alts)
    return BookResult("booked", appt_id)


# ---- Turn 4a: lookup and cancel -------------------------------------------------------------
# The patient's phone is part of every query, so a caller can only ever see or touch their own
# appointments. "Unknown phone" and "no appointments" look identical: nothing leaks.
FIND_APPTS_SQL = """
SELECT a.id, a.start_time, a.end_time, s.name AS service, p.name AS practitioner
FROM appointments a
JOIN practitioners p ON p.id = a.practitioner_id
JOIN services s ON s.id = a.service_id
JOIN clinics c ON c.id = p.clinic_id
WHERE a.patient_phone = $1 AND a.status = 'booked'
  AND (a.start_time AT TIME ZONE c.timezone)::date = $2
ORDER BY a.start_time
"""
# One statement checks "still booked" and changes it, so two cancels can't both pass a check.
CANCEL_SQL = (
    "UPDATE appointments SET status = 'cancelled'"
    " WHERE id = $1 AND patient_phone = $2 AND status = 'booked' RETURNING id"
)
STATE_SQL = "SELECT status FROM appointments WHERE id = $1 AND patient_phone = $2"
DB_ERRORS = (OSError, asyncpg.PostgresError, asyncpg.InterfaceError)


@dataclass(frozen=True)
class Appointment:
    id: int
    service: str
    practitioner_name: str
    start: datetime  # UTC
    end: datetime


@dataclass(frozen=True)
class CancelResult:
    status: Literal["cancelled", "already_cancelled", "not_found", "invalid", "error"]
    appointment_id: int | None = None
    reason: str | None = None


async def find_appointments(conn: asyncpg.Connection, phone: str, day: date) -> list[Appointment]:
    """Booked appointments for this phone on `day` (clinic-local date). A bad phone gives [].

    Raises TimeoutError / asyncpg errors on database trouble; the tool layer must say so plainly.
    """
    try:
        phone = normalize_phone(phone)
    except ValueError:
        return []
    rows = await conn.fetch(FIND_APPTS_SQL, phone, day, timeout=DB_TIMEOUT_S)
    return [Appointment(r["id"], r["service"], r["practitioner"], r["start_time"], r["end_time"])
            for r in rows]  # fmt: skip


async def cancel(conn: asyncpg.Connection, appointment_id: int, phone: str) -> CancelResult:
    """Cancel one appointment, only if `phone` owns it. Safe to repeat: the second call says so."""
    try:
        phone = normalize_phone(phone)
    except ValueError:
        return CancelResult("invalid", reason="bad_phone")
    try:
        done = await conn.fetchval(CANCEL_SQL, appointment_id, phone, timeout=DB_TIMEOUT_S)
        if done is not None:
            return CancelResult("cancelled", done)
        state = await conn.fetchval(STATE_SQL, appointment_id, phone, timeout=DB_TIMEOUT_S)
    except TimeoutError:
        return CancelResult("error", reason="timeout")
    except DB_ERRORS:
        return CancelResult("error", reason="db_error")
    if state == "cancelled":
        return CancelResult("already_cancelled", appointment_id)
    return CancelResult("not_found", reason="not_found")  # wrong id, or someone else's


# ---- Turn 4b: reschedule --------------------------------------------------------------------
# Looks at the old appointment whatever its status: after a successful move it IS cancelled, and
# a retry must still be able to find the key and say "already done".
OLD_APPT_SQL = """
SELECT a.service_id, a.practitioner_id, a.start_time, a.status, a.patient_name,
       p.clinic_id, c.timezone
FROM appointments a
JOIN practitioners p ON p.id = a.practitioner_id
JOIN clinics c ON c.id = p.clinic_id
WHERE a.id = $1 AND a.patient_phone = $2
"""


async def reschedule(
    conn: asyncpg.Connection,
    appointment_id: int,
    phone: str,
    new_start: datetime,
    practitioner_id: int | None = None,
    now: datetime | None = None,
) -> BookResult:
    """Move an appointment (same service; same doctor unless one is given). All or nothing.

    Never raises for database trouble. On "error" the outcome is UNKNOWN; retry only the
    identical request, which finds the committed move (replayed=True) or makes it exactly once.
    """
    try:
        return await _reschedule(conn, appointment_id, phone, new_start, practitioner_id, now)
    except TimeoutError:
        return BookResult("error", reason="timeout")
    except DB_ERRORS:
        return BookResult("error", reason="db_error")


async def _reschedule(conn, appointment_id, phone, new_start, practitioner_id, now) -> BookResult:
    try:
        phone = normalize_phone(phone)
    except ValueError:
        return BookResult("invalid", reason="bad_phone")
    if new_start.tzinfo is None:
        return BookResult("invalid", reason="bad_time")
    old = await conn.fetchrow(OLD_APPT_SQL, appointment_id, phone, timeout=DB_TIMEOUT_S)
    if old is None:  # wrong id, or someone else's: indistinguishable on purpose
        return BookResult("invalid", reason="not_found")
    pid = practitioner_id or old["practitioner_id"]
    key = idempotency_key("reschedule", old["clinic_id"], pid, old["service_id"], new_start, phone)
    live = await conn.fetchval(LIVE_KEY_SQL, key, timeout=DB_TIMEOUT_S)
    if live is not None:  # this exact move already happened
        return BookResult("booked", live, replayed=True)
    if old["status"] != "booked":
        return BookResult("invalid", reason="not_found")
    if pid == old["practitioner_id"] and new_start == old["start_time"]:
        return BookResult("invalid", reason="same_slot")
    day = new_start.astimezone(ZoneInfo(old["timezone"])).date()
    valid = await find_free_slots(
        conn, old["service_id"], day, pid, earliest=now, include_booked=True
    )
    slot = next((s for s in valid if s.start == new_start), None)
    if slot is None:
        return BookResult("invalid", reason="not_a_valid_slot")
    try:
        async with conn.transaction():  # cancel + insert + key commit together or not at all
            # Cancel FIRST: the new slot may overlap the patient's own old one.
            if await conn.fetchval(CANCEL_SQL, appointment_id, phone, timeout=DB_TIMEOUT_S):
                new_id = await conn.fetchval(
                    INSERT_APPT_SQL, pid, old["service_id"], old["patient_name"], phone,
                    slot.start, slot.end, timeout=DB_TIMEOUT_S,
                )  # fmt: skip
                await conn.execute(
                    INSERT_KEY_SQL, key, "reschedule", new_id, timeout=DB_TIMEOUT_S
                )
                return BookResult("booked", new_id)
    except asyncpg.ExclusionViolationError:  # the rollback already restored the old booking
        alts = await _nearest_free(conn, old["service_id"], day, new_start, now)
        return BookResult("slot_taken", reason="slot_taken", alternatives=alts)
    # Cancel matched nothing: a concurrent identical request moved it first, or it's gone.
    live = await conn.fetchval(LIVE_KEY_SQL, key, timeout=DB_TIMEOUT_S)
    if live is not None:
        return BookResult("booked", live, replayed=True)
    return BookResult("invalid", reason="not_found")
