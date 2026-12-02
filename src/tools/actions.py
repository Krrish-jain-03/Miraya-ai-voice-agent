"""Two-step changes: PREPARE validates and stores one action, EXECUTE performs exactly that action.

The model never passes arguments to the write step. What is read back to the caller is, by
construction, what gets written. Nothing here claims success unless the database returned an id.
"""

import time as clock
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Literal
from zoneinfo import ZoneInfo

from tools.booking import (
    DB_ERRORS,
    DB_TIMEOUT_S,
    BookResult,
    CancelResult,
    book,
    cancel,
    find_free_slots,
    reschedule,
)
from tools.keys import normalize_phone
from tools.lookup import Clinic, availability_text, parse_time, resolve, say_date, say_time

PENDING_TTL_S = 90  # a read-back older than this is stale: the caller may have moved on
MAX_ATTEMPTS = 3  # identical retries after an "unknown outcome" error

GET_APPT_SQL = """
SELECT a.service_id, a.practitioner_id, a.start_time, s.name AS service, p.name AS practitioner
FROM appointments a
JOIN services s ON s.id = a.service_id
JOIN practitioners p ON p.id = a.practitioner_id
WHERE a.id = $1 AND a.patient_phone = $2 AND a.status = 'booked'
"""
# Codes from booking.py mapped to plain words the model can speak. Anything else: generic.
REASONS = {
    "bad_phone": "that phone number is not valid",
    "missing_name": "the patient's name is missing",
    "bad_time": "that time was not understood",
    "not_a_valid_slot": "that time is no longer available",
    "not_found": "no matching booked appointment was found",
    "same_slot": "the appointment is already at that time",
    "unknown_service": "that service does not exist",
}
UNKNOWN_OUTCOME = (
    "I could not confirm whether it went through. Do NOT say it is done. Tell the caller "
    "plainly, and ask whether to try once more; a retry is safe and cannot double-book."
)
GAVE_UP = (
    "I could not confirm whether it went through, and retrying has not worked. Do NOT say it "
    "is done. Tell the caller plainly and suggest they call back shortly to check."
)


@dataclass
class PendingAction:
    kind: Literal["book", "cancel", "reschedule"]
    readback: str  # exactly what the caller hears before saying yes
    phone: str  # normalized E.164; never logged
    service_id: int | None = None
    practitioner_id: int | None = None
    start: datetime | None = None
    patient_name: str = ""
    appointment_id: int | None = None
    created: float = field(default_factory=clock.monotonic)
    attempts: int = 0
    speech: Any = None  # the SpeechHandle that read this action back to the caller

    def delivered(self) -> bool:
        """Receipt: the read-back finished playing and was not cut off; only then may yes count."""
        return self.speech is not None and self.speech.done() and not self.speech.interrupted

    def expired(self, now: float | None = None) -> bool:
        return (clock.monotonic() if now is None else now) - self.created > PENDING_TTL_S


@dataclass(frozen=True)
class Outcome:
    text: str  # what the model may say, written here and not by the model
    done: bool  # True: the action is finished (or impossible) and the pending slot is cleared


def spoken_phone(phone: str) -> str:
    """Digits one by one, so speech-to-text mistakes in ANY digit are audible to the caller."""
    return " ".join(phone[3:] if phone.startswith("+91") else phone[1:])


def good_phone(raw: str) -> str:
    try:
        return normalize_phone(raw)
    except ValueError:
        raise ValueError("That phone number is not valid. Ask the caller to repeat it.") from None


async def _require_free(db, clinic, service, doctor, day, start, now) -> None:
    """Courtesy check so the caller hears about a taken slot early. book() stays the authority."""
    svc_id = clinic.services[service][0]
    doc_id = clinic.doctors[doctor][0]
    free = await find_free_slots(db, svc_id, day, doc_id, earliest=now)
    if start not in {s.start for s in free}:
        alternatives = await availability_text(db, clinic, service, day, doctor, now)
        raise ValueError(f"{doctor} is not free for {service} at {say_time(start)}. {alternatives}")


async def _only_doctor_free(db, clinic, svc, day, start, at_time, now) -> str:
    """The one doctor who offers `svc` AND is free at `start`; otherwise ask the caller.
    Asking "Dr. Sharma or Dr. Nair?" for 9 AM is wrong when Dr. Nair works evenings only."""
    options = clinic.offers.get(svc, ())
    if len(options) > 1:
        free = await find_free_slots(db, clinic.services[svc][0], day, earliest=now)
        at_start = {s.practitioner_name for s in free if s.start == start}
        options = [o for o in options if o in at_start]
        if not options:  # nobody free then: the caller hears the nearest free times instead
            raise ValueError(await availability_text(db, clinic, svc, day, None, now, at_time))
    if len(options) != 1:
        names = ", ".join(options) or "nobody"
        raise ValueError(f"Which doctor? At {say_time(start)}, {svc} is free with: {names}.")
    return options[0]


async def prepare_booking(
    db, clinic: Clinic, service, doctor, day: date, at_time, patient_name, phone, now=None
) -> PendingAction:
    svc = resolve(clinic.services, service, "service")
    tz = ZoneInfo(clinic.timezone)
    start = datetime.combine(day, parse_time(at_time), tzinfo=tz)
    if doctor:
        doc = resolve(clinic.doctors, doctor, "doctor")
    else:  # the caller did not name one: pick it only if the choice is unambiguous
        doc = await _only_doctor_free(db, clinic, svc, day, start, at_time, now)
    phone, name = good_phone(phone), patient_name.strip()
    if not name:
        raise ValueError("The patient's name is needed. Ask for it.")
    await _require_free(db, clinic, svc, doc, day, start, now)
    readback = (
        f"{svc} with {doc} on {say_date(day)} at {say_time(start)} for {name}, "
        f"phone number {spoken_phone(phone)}"
    )
    return PendingAction("book", readback, phone, clinic.services[svc][0], clinic.doctors[doc][0],
                         start, name)  # fmt: skip


async def _owned_appointment(db, clinic, appointment_id, phone):
    """The caller's own booked appointment, or one message that fits wrong id AND wrong phone."""
    row = await db.fetchrow(GET_APPT_SQL, appointment_id, phone, timeout=DB_TIMEOUT_S)
    if row is None:
        raise ValueError("No booked appointment matches that reference and phone number.")
    return row, row["start_time"].astimezone(ZoneInfo(clinic.timezone))


async def prepare_cancel(db, clinic: Clinic, appointment_id: int, phone: str) -> PendingAction:
    phone = good_phone(phone)
    row, when = await _owned_appointment(db, clinic, appointment_id, phone)
    readback = (
        f"cancel the {row['service']} with {row['practitioner']} on {say_date(when.date())} "
        f"at {say_time(when)}, for phone number {spoken_phone(phone)}"
    )
    return PendingAction("cancel", readback, phone, appointment_id=appointment_id)


async def prepare_reschedule(
    db, clinic: Clinic, appointment_id, phone, day: date, at_time, doctor=None, now=None
) -> PendingAction:
    phone = good_phone(phone)
    row, old = await _owned_appointment(db, clinic, appointment_id, phone)
    doc = resolve(clinic.doctors, doctor, "doctor") if doctor else row["practitioner"]
    doc_id = clinic.doctors[doc][0]
    start = datetime.combine(day, parse_time(at_time), tzinfo=ZoneInfo(clinic.timezone))
    if doc_id == row["practitioner_id"] and start == row["start_time"]:
        raise ValueError("The appointment is already at that time.")
    await _require_free(db, clinic, row["service"], doc, day, start, now)
    readback = (
        f"move the {row['service']} from {say_date(old.date())} at {say_time(old)} to "
        f"{doc} on {say_date(day)} at {say_time(start)}, for phone number {spoken_phone(phone)}"
    )
    return PendingAction("reschedule", readback, phone, row["service_id"], doc_id, start,
                         appointment_id=appointment_id)  # fmt: skip


def _outcome(r: BookResult | CancelResult, p: PendingAction, clinic: Clinic) -> Outcome:
    """Words for a finished request. 'Confirmed' appears only when the database returned an id."""
    if r.status in ("booked", "cancelled"):
        done = {"book": "booked", "cancel": "cancelled", "reschedule": "moved"}[p.kind]
        ref = r.appointment_id
        return Outcome(f"Confirmed: the appointment is {done}. Reference number {ref}.", True)
    if r.status == "already_cancelled":
        return Outcome("That appointment was already cancelled earlier.", True)
    if r.status == "slot_taken":
        tz = ZoneInfo(clinic.timezone)
        alts = "; ".join(f"{a.practitioner_name} at {say_time(a.start.astimezone(tz))}"
                         for a in r.alternatives)  # fmt: skip
        return Outcome(f"That time was just taken. Nearby free times: {alts}.", True)
    why = REASONS.get(r.reason, "the request was not valid")
    return Outcome(f"It could not be done: {why}.", True)


async def _run(conn, p: PendingAction, now) -> BookResult | CancelResult:
    if p.kind == "book":
        return await book(conn, p.service_id, p.practitioner_id, p.start, p.patient_name, p.phone,
                          now)  # fmt: skip
    if p.kind == "cancel":
        return await cancel(conn, p.appointment_id, p.phone)
    return await reschedule(conn, p.appointment_id, p.phone, p.start, p.practitioner_id, now)


async def execute(pool, clinic: Clinic, p: PendingAction, now=None) -> Outcome:
    """Perform the stored action. An unknown outcome keeps it pending: the retry is identical,
    so it derives the identical idempotency key and cannot double-book."""
    p.attempts += 1
    try:
        async with pool.acquire(timeout=DB_TIMEOUT_S) as conn:
            result = await _run(conn, p, now)
    except (TimeoutError, *DB_ERRORS):
        result = None  # could not even reach the database
    if result is None or result.status == "error":
        if p.attempts >= MAX_ATTEMPTS:
            return Outcome(GAVE_UP, True)
        return Outcome(UNKNOWN_OUTCOME, False)
    return _outcome(result, p, clinic)
