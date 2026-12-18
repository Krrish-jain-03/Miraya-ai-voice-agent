"""Booking service layer: plain async functions over asyncpg. No LiveKit imports on purpose.

Every function takes clinic-local dates and times and the loaded Clinic. The database is the
final authority (unique indexes, the shift trigger, CHECKs); the checks here exist so the caller
hears a reason and nearby alternatives instead of a constraint error.
"""

import random
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Literal

import asyncpg

from tools.availability import Slot, diagnose
from tools.clinic import DB_TIMEOUT_S, SLOT_MINUTES, Clinic
from tools.keys import callback_key, idempotency_key, normalize_booking_code, normalize_phone

DB_ERRORS = (OSError, asyncpg.PostgresError, asyncpg.InterfaceError)
CODE_TRIES = 6  # a 4-digit code can collide; pick another and try again
KEY_GENERATIONS = 20  # re-booking a slot after cancelling it needs a fresh key

INSERT_APPT_SQL = (
    "INSERT INTO appointments (booking_code, doctor_id, patient_id, appointment_date, slot_start,"
    " slot_end, idempotency_key, quoted_fee_inr, rescheduled_from_id)"
    " VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9) RETURNING id"
)
BY_KEY_SQL = "SELECT id, booking_code, status FROM appointments WHERE idempotency_key = $1"
# D-066: patient and appointment in ONE statement. A statement is atomic on its own, so a failed
# insert also undoes the patient upsert, without BEGIN/SAVEPOINT/RELEASE/COMMIT round trips.
BOOK_SQL = (
    "WITH p AS (INSERT INTO patients (phone, name) VALUES ($2, $3)"
    " ON CONFLICT (phone, name_key) DO UPDATE SET name = patients.name RETURNING id)"
    " INSERT INTO appointments (booking_code, doctor_id, patient_id, appointment_date, slot_start,"
    " slot_end, idempotency_key, quoted_fee_inr)"
    " SELECT $1, $4, p.id, $5, $6, $7, $8, $9 FROM p RETURNING id"
)


class _Concurrent(Exception):
    """Another request changed the old appointment first; the transaction rolls back."""


@dataclass(frozen=True)
class BookResult:
    status: Literal["booked", "invalid", "unavailable", "error"]
    appointment_id: int | None = None
    booking_code: str | None = None
    reason: str | None = None  # a code for the tool layer, never free text from user input
    detail: str = ""  # facts for the caller, written by code
    alternatives: tuple[Slot, ...] = ()
    replayed: bool = False  # True when a retry found the original booking


def _slot_end(start: time) -> time:
    return (datetime.combine(date.min, start) + timedelta(minutes=SLOT_MINUTES)).time()


async def _pick_key(conn, base: str):
    """The key for this request, and the live booking that already holds it (if any).

    A retry derives the same base key and finds its own booking. A key left on a cancelled or
    moved appointment is stale: re-booking that slot uses the next generation of the key."""
    for gen in range(KEY_GENERATIONS):
        key = base if gen == 0 else f"{base}:{gen}"
        row = await conn.fetchrow(BY_KEY_SQL, key, timeout=DB_TIMEOUT_S)
        if row is None:
            return key, None
        if row["status"] == "booked":
            return key, row
    raise RuntimeError("too many stale keys for one request")


async def _insert(conn, sql: str, *args):
    """Run an appointment INSERT ... RETURNING id with a fresh booking code as $1; retries on a
    code collision. Inside a transaction (reschedule's, or an eval's) a savepoint keeps that
    transaction usable after a failed insert; outside one the statement is its own (D-066)."""
    for _ in range(CODE_TRIES):
        code = f"MRC-{random.randrange(10000):04d}"
        try:
            if conn.is_in_transaction():
                async with conn.transaction():
                    new_id = await conn.fetchval(sql, code, *args, timeout=DB_TIMEOUT_S)
            else:
                new_id = await conn.fetchval(sql, code, *args, timeout=DB_TIMEOUT_S)
            return new_id, code
        except asyncpg.UniqueViolationError as e:
            if e.constraint_name != "appointments_booking_code_key":
                raise
    raise RuntimeError("could not find a free booking code")


async def _lost_race(conn, clinic, e, key, day, start, doctor, now) -> BookResult:
    """The database refused the insert: say which rule it was, or replay an identical request."""
    name = getattr(e, "constraint_name", "") or ""
    # An identical concurrent request: the winner committed our key. Whichever index the loser
    # tripped on first (the slot or the key), the answer is the winner's booking, not a clash.
    row = await conn.fetchrow(BY_KEY_SQL, key, timeout=DB_TIMEOUT_S)
    if row and row["status"] == "booked":
        return BookResult("booked", row["id"], row["booking_code"], replayed=True)
    if name == "uq_appointments_patient_slot":
        return BookResult(
            "unavailable", reason="patient_double_booked",
            detail="This patient already has an appointment at that time.",
        )  # fmt: skip
    if isinstance(e, asyncpg.CheckViolationError):  # the shift trigger: the guard behind diagnose
        return BookResult("invalid", reason="not_a_valid_slot")
    av = await diagnose(conn, clinic, day, start, doctor.specialty, doctor, now)
    code = av.code if not av.ok else "slot_already_booked"
    return BookResult("unavailable", reason=code, detail=av.detail, alternatives=av.alternatives)


async def book(
    conn: asyncpg.Connection,
    clinic: Clinic,
    doctor_id: int,
    day: date,
    start: time,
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
        return await _book(conn, clinic, doctor_id, day, start, patient_name, phone, now)
    except TimeoutError:
        return BookResult("error", reason="timeout")
    except DB_ERRORS:
        return BookResult("error", reason="db_error")


async def _book(conn, clinic, doctor_id, day, start, patient_name, phone, now) -> BookResult:
    try:
        phone = normalize_phone(phone)
    except ValueError:
        return BookResult("invalid", reason="bad_phone")
    name = patient_name.strip()
    if not name:
        return BookResult("invalid", reason="missing_name")
    doctor = next((d for d in clinic.doctors.values() if d.id == doctor_id), None)
    if doctor is None:
        return BookResult("invalid", reason="unknown_doctor")
    av = await diagnose(conn, clinic, day, start, doctor.specialty, doctor, now)
    base = idempotency_key("book", clinic.id, doctor.id, day, start, phone)
    key, live = await _pick_key(conn, base)
    if live is not None:  # a retry of a request that already succeeded
        return BookResult("booked", live["id"], live["booking_code"], replayed=True)
    if not av.ok:
        return BookResult("unavailable", reason=av.code, detail=av.detail,
                          alternatives=av.alternatives)  # fmt: skip
    try:  # patient and appointment commit together or not at all: one statement (D-066)
        new_id, code = await _insert(conn, BOOK_SQL, phone, name, doctor.id, day, start,
                                     _slot_end(start), key, doctor.fee)  # fmt: skip
    except (asyncpg.UniqueViolationError, asyncpg.CheckViolationError) as e:
        return await _lost_race(conn, clinic, e, key, day, start, doctor, now)
    return BookResult("booked", new_id, code)


# ---- lookup and cancel -----------------------------------------------------------------------
# The patient's phone is part of every query, so a caller can only ever see or touch their own
# appointments. "Unknown phone" and "no appointments" look identical: nothing leaks.
FIND_APPTS_SQL = """
SELECT a.id, a.booking_code, a.appointment_date, a.slot_start, d.name AS doctor, d.specialty
FROM appointments a
JOIN patients p ON p.id = a.patient_id
JOIN doctors d ON d.id = a.doctor_id
WHERE p.phone = $1 AND a.status = 'booked'
  AND ($2::date IS NULL OR a.appointment_date = $2)
  AND ($3::text IS NULL OR a.booking_code = $3)
ORDER BY a.appointment_date, a.slot_start
"""
# Same patient (phone, and name when known) at the same day and time: the early version of the
# uq_appointments_patient_slot rule, so the caller is told before giving every detail.
CLASH_SQL = """
SELECT d.name AS doctor, d.specialty
FROM appointments a
JOIN patients p ON p.id = a.patient_id
JOIN doctors d ON d.id = a.doctor_id
WHERE p.phone = $1 AND ($2::text IS NULL OR p.name_key = lower(btrim($2)))
  AND a.status = 'booked' AND a.appointment_date = $3 AND a.slot_start = $4
"""
# One statement checks "still booked" and changes it, so two cancels can't both pass a check.
CANCEL_SQL = (
    "UPDATE appointments a SET status = 'cancelled' FROM patients p"
    " WHERE a.patient_id = p.id AND a.booking_code = $1 AND p.phone = $2"
    " AND a.status = 'booked' RETURNING a.id"
)
STATE_SQL = (
    "SELECT a.status FROM appointments a JOIN patients p ON p.id = a.patient_id"
    " WHERE a.booking_code = $1 AND p.phone = $2"
)


@dataclass(frozen=True)
class Appointment:
    id: int
    booking_code: str
    day: date
    start: time
    doctor: str
    specialty: str


@dataclass(frozen=True)
class CancelResult:
    status: Literal["cancelled", "already_cancelled", "not_found", "invalid", "error"]
    appointment_id: int | None = None
    reason: str | None = None


async def find_appointments(
    conn: asyncpg.Connection, phone: str, day: date | None = None, booking_code: str | None = None
) -> list[Appointment]:
    """Booked appointments for this phone on `day` and/or with this code. A bad phone gives [].

    Raises TimeoutError / asyncpg errors on database trouble; the tool layer must say so plainly.
    """
    try:
        phone = normalize_phone(phone)
        code = normalize_booking_code(booking_code) if booking_code else None
    except ValueError:
        return []
    rows = await conn.fetch(FIND_APPTS_SQL, phone, day, code, timeout=DB_TIMEOUT_S)
    return [Appointment(r["id"], r["booking_code"], r["appointment_date"], r["slot_start"],
                        r["doctor"], r["specialty"]) for r in rows]  # fmt: skip


async def patient_clash(conn, phone: str, day: date, start: time, name: str | None = None) -> str:
    """Words for the caller if this patient already holds a booked slot then, else ""."""
    try:
        phone = normalize_phone(phone)
    except ValueError:
        return ""
    row = await conn.fetchrow(CLASH_SQL, phone, name, day, start, timeout=DB_TIMEOUT_S)
    if row is None:
        return ""
    return (f"This patient already has a {row['specialty']} appointment with {row['doctor']} at "
            f"that time, and one patient cannot have two at once. Offer a different time.")


async def cancel(conn: asyncpg.Connection, booking_code: str, phone: str) -> CancelResult:
    """Cancel one appointment, only if `phone` owns it. Safe to repeat: the second call says so."""
    try:
        phone = normalize_phone(phone)
        code = normalize_booking_code(booking_code)
    except ValueError:
        return CancelResult("invalid", reason="bad_phone")
    try:
        done = await conn.fetchval(CANCEL_SQL, code, phone, timeout=DB_TIMEOUT_S)
        if done is not None:
            return CancelResult("cancelled", done)
        state = await conn.fetchval(STATE_SQL, code, phone, timeout=DB_TIMEOUT_S)
    except TimeoutError:
        return CancelResult("error", reason="timeout")
    except DB_ERRORS:
        return CancelResult("error", reason="db_error")
    if state == "cancelled":
        return CancelResult("already_cancelled")
    return CancelResult("not_found", reason="not_found")  # wrong code, or someone else's


# ---- reschedule ------------------------------------------------------------------------------
OLD_APPT_SQL = """
SELECT a.id, a.doctor_id, a.patient_id, a.appointment_date, a.slot_start, a.status
FROM appointments a JOIN patients p ON p.id = a.patient_id
WHERE a.booking_code = $1 AND p.phone = $2
"""
MOVE_OLD_SQL = (
    "UPDATE appointments SET status = 'rescheduled' WHERE id = $1 AND status = 'booked'"
    " RETURNING id"
)


async def reschedule(
    conn: asyncpg.Connection,
    clinic: Clinic,
    booking_code: str,
    phone: str,
    new_day: date,
    new_start: time,
    doctor_id: int | None = None,
    now: datetime | None = None,
) -> BookResult:
    """Move an appointment (same doctor unless one is given). ONE transaction: the new booking is
    inserted (linked by rescheduled_from_id) and only then is the old row marked 'rescheduled',
    so a failed or taken new slot never touches the original.

    Never raises for database trouble. On "error" the outcome is UNKNOWN; retry only the
    identical request, which finds the committed move (replayed=True) or makes it exactly once.
    """
    try:
        return await _reschedule(conn, clinic, booking_code, phone, new_day, new_start, doctor_id,
                                 now)  # fmt: skip
    except TimeoutError:
        return BookResult("error", reason="timeout")
    except DB_ERRORS:
        return BookResult("error", reason="db_error")


async def _reschedule(conn, clinic, booking_code, phone, new_day, new_start, doctor_id, now):
    try:
        phone = normalize_phone(phone)
        code = normalize_booking_code(booking_code)
    except ValueError:
        return BookResult("invalid", reason="bad_phone")
    old = await conn.fetchrow(OLD_APPT_SQL, code, phone, timeout=DB_TIMEOUT_S)
    if old is None:  # wrong code, or someone else's: indistinguishable on purpose
        return BookResult("invalid", reason="not_found")
    doctor = clinic.by_id(doctor_id or old["doctor_id"])
    base = idempotency_key("reschedule", clinic.id, doctor.id, new_day, new_start, phone)
    key, live = await _pick_key(conn, base)
    if live is not None:  # this exact move already happened
        return BookResult("booked", live["id"], live["booking_code"], replayed=True)
    if old["status"] != "booked":
        return BookResult("invalid", reason="not_found")
    if (doctor.id, new_day, new_start) == (old["doctor_id"], old["appointment_date"],
                                           old["slot_start"]):  # fmt: skip
        return BookResult("invalid", reason="same_slot")
    av = await diagnose(conn, clinic, new_day, new_start, doctor.specialty, doctor, now)
    if not av.ok:
        return BookResult("unavailable", reason=av.code, detail=av.detail,
                          alternatives=av.alternatives)  # fmt: skip
    try:
        async with conn.transaction():  # insert new + mark old commit together or not at all
            new_id, new_code = await _insert(
                conn, INSERT_APPT_SQL, doctor.id, old["patient_id"], new_day, new_start,
                _slot_end(new_start), key, doctor.fee, old["id"],
            )  # fmt: skip
            if await conn.fetchval(MOVE_OLD_SQL, old["id"], timeout=DB_TIMEOUT_S) is None:
                raise _Concurrent
    except _Concurrent:  # a concurrent change won: the rollback left everything as it was
        live = await conn.fetchrow(BY_KEY_SQL, key, timeout=DB_TIMEOUT_S)
        if live and live["status"] == "booked":
            return BookResult("booked", live["id"], live["booking_code"], replayed=True)
        return BookResult("invalid", reason="not_found")
    except (asyncpg.UniqueViolationError, asyncpg.CheckViolationError) as e:
        return await _lost_race(conn, clinic, e, key, new_day, new_start, doctor, now)
    return BookResult("booked", new_id, new_code)


# ---- callback requests (D-081) ---------------------------------------------------------------
CALLBACK_SQL = (
    "INSERT INTO callback_requests (clinic_id, phone, caller_name, topic, idempotency_key)"
    " VALUES ($1, $2, $3, $4, $5) ON CONFLICT (idempotency_key) DO NOTHING RETURNING id"
)
CALLBACK_BY_KEY_SQL = "SELECT id FROM callback_requests WHERE idempotency_key = $1"


@dataclass(frozen=True)
class CallbackResult:
    status: Literal["requested", "invalid", "error"]
    request_id: int | None = None
    reason: str | None = None
    replayed: bool = False  # True: the same request was already stored (a retry or a repeat)


async def request_callback(
    conn: asyncpg.Connection, clinic: Clinic, phone: str, name: str, topic: str, day: date
) -> CallbackResult:
    """Store one callback request for the front desk. Never raises for database trouble: on
    "error" the outcome is unknown, and the identical retry finds the stored row by its key."""
    try:
        phone = normalize_phone(phone)
        key = callback_key(clinic.id, topic, phone, day)
    except ValueError:
        return CallbackResult("invalid", reason="bad_phone")
    if not name.strip():
        return CallbackResult("invalid", reason="missing_name")
    try:
        new = await conn.fetchval(CALLBACK_SQL, clinic.id, phone, name.strip(), topic, key,
                                  timeout=DB_TIMEOUT_S)  # fmt: skip
        if new is not None:
            return CallbackResult("requested", new)
        old = await conn.fetchval(CALLBACK_BY_KEY_SQL, key, timeout=DB_TIMEOUT_S)
    except TimeoutError:
        return CallbackResult("error", reason="timeout")
    except DB_ERRORS:
        return CallbackResult("error", reason="db_error")
    return CallbackResult("requested", old, replayed=True)
