"""Two-step changes: PREPARE validates and stores one action, EXECUTE performs exactly that action.

The model never passes arguments to the write step. What is read back to the caller is, by
construction, what gets written. Nothing here claims success unless the database returned an id.
"""

import re
import time as clock
from dataclasses import dataclass, field
from datetime import date, time
from typing import Any, Literal

from tools.availability import diagnose, spoken_slots
from tools.booking import (
    DB_ERRORS,
    DB_TIMEOUT_S,
    BookResult,
    CallbackResult,
    CancelResult,
    book,
    cancel,
    find_appointments,
    patient_clash,
    request_callback,
    reschedule,
)
from tools.keys import normalize_phone
from tools.lookup import (
    Clinic,
    parse_time,
    resolve_doctor,
    resolve_specialty,
    say_date,
    say_time,
)

PENDING_TTL_S = 90  # a read-back older than this is stale: the caller may have moved on
MAX_ATTEMPTS = 3  # identical retries after an "unknown outcome" error

# Codes from booking.py mapped to plain words the model can speak. Anything else: generic.
REASONS = {
    "bad_phone": "that phone number or booking code is not valid",
    "missing_name": "the patient's name is missing",
    "not_a_valid_slot": "that time is not a bookable slot",
    "not_found": "no matching booked appointment was found",
    "same_slot": "the appointment is already at that time",
    "unknown_doctor": "that doctor does not exist",
    "patient_double_booked": "this patient already has an appointment at that time",
    "slot_already_booked": "that time was just taken",
}
# D-081: said by code once the request row exists. No time is promised: nobody has one to give.
CALLBACK_SAID = ("Your request is with the front desk. They will call you back on the number "
                 "ending {last4} during clinic hours.")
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
    kind: Literal["book", "cancel", "reschedule", "callback"]
    readback: str  # exactly what the caller hears before saying yes
    phone: str  # normalized +91XXXXXXXXXX; never logged
    doctor_id: int | None = None
    day: date | None = None
    start: time | None = None
    patient_name: str = ""
    booking_code: str | None = None  # the appointment to cancel or move
    topic: str = ""  # callback only: a category from CALLBACK_TOPICS, never the caller's words
    created: float = field(default_factory=clock.monotonic)
    attempts: int = 0
    speech: Any = None  # the SpeechHandle that read this action back to the caller

    def delivered(self) -> bool:
        """Receipt: the read-back finished playing and was not cut off; only then may yes count."""
        return self.speech is not None and self.speech.done() and not self.speech.interrupted

    def expired(self, now: float | None = None) -> bool:
        return (clock.monotonic() if now is None else now) - self.created > PENDING_TTL_S

    def separate_from(self, other: "PendingAction") -> bool:
        """A second request, not a correction of `other` (D-086). Strict on purpose: a corrected
        name OR a corrected slot must still replace the old details, so a booking is separate only
        when the patient and the slot both differ. Moving what was being cancelled is a change of
        mind about one appointment."""
        if self.kind != other.kind:
            return self.booking_code is None or self.booking_code != other.booking_code
        slots = [(p.doctor_id, p.day, p.start) for p in (self, other)]
        return (self.kind == "book" and slots[0] != slots[1]
                and self.patient_name.lower() != other.patient_name.lower())  # fmt: skip


@dataclass(frozen=True)
class Outcome:
    text: str  # what the model may say, written here and not by the model
    done: bool  # True: the action is finished (or impossible) and the pending slot is cleared
    say: str = ""  # success only: the exact words for the caller, spoken by code (D-046)


def spoken_phone(phone: str) -> str:
    """Digits one by one, so speech-to-text mistakes in ANY digit are audible to the caller."""
    return " ".join(phone[3:] if phone.startswith("+91") else phone[1:])


def spoken_code(code: str) -> str:
    """MRC-4821 -> "M R C 4 8 2 1": the caller can write it down."""
    return " ".join(c for c in code if c.isalnum())


def good_phone(raw: str) -> str:
    try:
        return normalize_phone(raw)
    except ValueError:
        raise ValueError("That phone number is not valid. Ask the caller to repeat it.") from None


# D-075: under a noisy line the speech-to-text heard "Named, test patient" for "Name Test Patient"
# and the booking was made under that. Whole words only, so "Nameer" is untouched.
FIELD_CUE = re.compile(r"^\s*(?:(?:my |the |patient )?name(?:d| is)?|this is)\b[\s,.:;-]*", re.I)


def clean_name(raw: str) -> str:
    """The caller's name without a leading spoken field cue ("name is", "named")."""
    return FIELD_CUE.sub("", raw, count=1).strip()


async def _pick_doctor(db, clinic, spec, day, start, now):
    """The one doctor of `spec` free at `start`. Nobody free: the structured reason and the
    nearest options (ValueError). Several free: ask the caller."""
    av = await diagnose(db, clinic, day, start, spec, None, now)
    if not av.ok:
        raise ValueError(av.text())
    names = sorted({s.doctor for s in av.slots})
    if len(names) != 1:
        raise ValueError(f"Which doctor? At {say_time(start)}, {spec} is free with: "
                         f"{', '.join(names)}.")  # fmt: skip
    return clinic.doctors[names[0]]


async def prepare_booking(
    db, clinic: Clinic, specialty, doctor, day: date, at_time, patient_name, phone, now=None
) -> PendingAction:
    start = parse_time(at_time, clinic)
    doc = resolve_doctor(clinic, doctor) if doctor else None
    spec = doc.specialty if doc else resolve_specialty(clinic, specialty)
    if doc and specialty and spec.lower() not in specialty.lower():
        wanted = resolve_specialty(clinic, specialty)
        names = ", ".join(d.name for d in clinic.doctors_in(wanted))
        raise ValueError(f"{doc.name} is a {spec} doctor, not {wanted}. {wanted} doctors: {names}.")
    phone, name = good_phone(phone), clean_name(patient_name)
    if not name:
        raise ValueError("The patient's name is needed. Ask for it.")
    if clash := await patient_clash(db, phone, day, start, name):  # before the read-back, not after
        raise ValueError(clash)
    if doc is None:
        doc = await _pick_doctor(db, clinic, spec, day, start, now)
    else:
        av = await diagnose(db, clinic, day, start, spec, doc, now)
        if not av.ok:
            raise ValueError(av.text())
    readback = (
        f"{spec} consultation with {doc.name} on {say_date(day)} at {say_time(start)} for "
        f"{name}, phone number {spoken_phone(phone)}"
    )
    return PendingAction("book", readback, phone, doc.id, day, start, name)


WHICH_TIME = re.compile(r"\d{1,2}(?::\d{2})?\s*(?:[ap]\.?\s?m\b\.?)?", re.I)
WHICH_FILLER = {"dr", "doctor", "with", "at", "the", "one", "appointment"}


async def _owned(db, clinic, phone, code, day=None, which=None):
    """The caller's own booked appointment, found by phone plus booking code and/or day (D-042:
    no separate lookup step). One message fits wrong code AND wrong phone; two matches are listed
    so the caller can pick."""
    if not code and not day:
        raise ValueError("Ask the caller for the day of the appointment or its booking code.")
    try:
        found = await find_appointments(db, phone, day, code)
    except ValueError:
        found = []
    if not found:
        raise ValueError("No booked appointment matches those details and phone number.")
    if len(found) > 1 and which:  # a time ("5 pm"), a doctor / specialty word, or both (D-057:
        if said := WHICH_TIME.search(which):  # the model copied a whole listed line back)
            found = [a for a in found if a.start == parse_time(said[0], clinic)]
        words = [w for w in re.findall(r"[a-z]+", WHICH_TIME.sub(" ", which.lower()))
                 if w not in WHICH_FILLER]
        if len(found) > 1 and words:
            found = [a for a in found
                     if any(w in f"{a.doctor} {a.specialty}".lower() for w in words)]
    if len(found) > 1:
        listed = "; ".join(f"{a.specialty} with {a.doctor} at {say_time(a.start)}" for a in found)
        raise ValueError(f"More than one appointment matches: {listed}. Ask which one, then call "
                         "this tool again with which set to the caller's choice.")
    if not found:
        raise ValueError("No booked appointment matches those details and phone number.")
    return found[0]


async def prepare_cancel(
    db, clinic: Clinic, booking_code: str | None, phone: str, day: date | None = None,
    which: str | None = None,
) -> PendingAction:
    phone = good_phone(phone)
    appt = await _owned(db, clinic, phone, booking_code, day, which)
    readback = (
        f"cancel the {appt.specialty} consultation with {appt.doctor} on {say_date(appt.day)} "
        f"at {say_time(appt.start)}, for phone number {spoken_phone(phone)}"
    )
    return PendingAction("cancel", readback, phone, booking_code=appt.booking_code)


async def prepare_reschedule(
    db, clinic: Clinic, booking_code, phone, day: date, at_time, doctor=None, now=None,
    current_day: date | None = None, which: str | None = None,
) -> PendingAction:
    phone = good_phone(phone)
    appt = await _owned(db, clinic, phone, booking_code, current_day, which)
    start = parse_time(at_time, clinic)
    doc = resolve_doctor(clinic, doctor) if doctor else clinic.doctors[appt.doctor]
    if doc.specialty != appt.specialty:
        raise ValueError(f"This is a {appt.specialty} appointment; {doc.name} is {doc.specialty}.")
    if (doc.name, day, start) == (appt.doctor, appt.day, appt.start):
        raise ValueError("The appointment is already at that time.")
    av = await diagnose(db, clinic, day, start, doc.specialty, doc, now)
    if not av.ok:
        raise ValueError(av.text())
    readback = (
        f"move the {appt.specialty} consultation from {say_date(appt.day)} at "
        f"{say_time(appt.start)} to {doc.name} on {say_date(day)} at {say_time(start)}, "
        f"for phone number {spoken_phone(phone)}"
    )
    return PendingAction("reschedule", readback, phone, doc.id, day, start,
                         booking_code=appt.booking_code)  # fmt: skip


async def prepare_callback(phone, caller_name, topic, today: date) -> PendingAction:
    """A front-desk callback request (D-081), read back like a booking before anything is saved.
    The caller hears the number digit by digit: a callback to a misheard number reaches nobody."""
    phone, name = good_phone(phone), clean_name(caller_name)
    if not name:
        raise ValueError("The caller's name is needed for the front desk. Ask for it.")
    readback = (f"a call back from the front desk about {topic}, for {name}, "
                f"phone number {spoken_phone(phone)}")  # fmt: skip
    return PendingAction("callback", readback, phone, day=today, patient_name=name, topic=topic)


def _outcome(
    r: BookResult | CancelResult | CallbackResult, p: PendingAction, clinic: Clinic
) -> Outcome:
    """Words for a finished request. 'Confirmed' appears only when the database returned an id."""
    if r.status == "requested" and r.request_id is not None:
        said = CALLBACK_SAID.format(last4=" ".join(p.phone[-4:]))
        return Outcome(f"Confirmed: the callback request is stored. {said}", True, said)
    if r.status in ("booked", "cancelled"):
        done = {"book": "booked", "cancel": "cancelled", "reschedule": "moved"}[p.kind]
        code = getattr(r, "booking_code", None)
        tail = f" Booking code {spoken_code(code)}." if code else ""
        said = f"The appointment is {done}."
        if code:
            said += f" Your booking code is {spoken_code(code)}."
        return Outcome(f"Confirmed: the appointment is {done}.{tail}", True, said)
    if r.status == "already_cancelled":
        return Outcome("That appointment was already cancelled earlier.", True)
    if r.status == "unavailable":
        why = REASONS.get(r.reason, f"it is not available ({r.reason})")
        options = spoken_slots(r.alternatives, asked=p.day) if r.alternatives else ""
        alts = f" Nearest options: {options}." if options else ""
        return Outcome(f"It could not be done: {why}. {r.detail}{alts}".replace("  ", " "), True)
    why = REASONS.get(r.reason, "the request was not valid")
    return Outcome(f"It could not be done: {why}.", True)


async def _run(conn, clinic, p: PendingAction, now) -> BookResult | CancelResult | CallbackResult:
    if p.kind == "callback":
        return await request_callback(conn, clinic, p.phone, p.patient_name, p.topic, p.day)
    if p.kind == "book":
        return await book(conn, clinic, p.doctor_id, p.day, p.start, p.patient_name, p.phone, now)
    if p.kind == "cancel":
        return await cancel(conn, p.booking_code, p.phone)
    return await reschedule(conn, clinic, p.booking_code, p.phone, p.day, p.start, p.doctor_id,
                            now)  # fmt: skip


async def execute(pool, clinic: Clinic, p: PendingAction, now=None) -> Outcome:
    """Perform the stored action. An unknown outcome keeps it pending: the retry is identical,
    so it derives the identical idempotency key and cannot double-book."""
    p.attempts += 1
    try:
        async with pool.acquire(timeout=DB_TIMEOUT_S) as conn:
            result = await _run(conn, clinic, p, now)
    except (TimeoutError, *DB_ERRORS):
        result = None  # could not even reach the database
    if result is None or result.status == "error":
        if p.attempts >= MAX_ATTEMPTS:
            return Outcome(GAVE_UP, True)
        return Outcome(UNKNOWN_OUTCOME, False)
    return _outcome(result, p, clinic)
