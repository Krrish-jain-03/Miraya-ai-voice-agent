"""The clinic as data: doctors, fees, conditions and hours loaded from the database, plus the
small helpers that turn dates and times into spoken words. No LiveKit imports."""

import re
from dataclasses import dataclass
from datetime import date, datetime, time

import asyncpg

DB_TIMEOUT_S = 3.0  # per-query timeout; asyncpg cancels the query on the server too
SLOT_MINUTES = 15  # one consultation; the same number is in the appointments CHECK constraints
DAY_NAMES = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")


def say_date(d: date) -> str:
    return f"{d:%A} {d.day} {d:%B}"


def say_time(t: datetime | time) -> str:
    return f"{t.hour % 12 or 12}:{t.minute:02d} {'AM' if t.hour < 12 else 'PM'}"


@dataclass(frozen=True)
class Doctor:
    id: int
    name: str
    specialty: str
    fee: int  # rupees, flat per visit
    conditions: tuple[str, ...] = ()
    pronouns: str = ""
    qualifications: str = ""
    hours: str = ""  # "Monday to Saturday, 10:00 AM to 2:00 PM"


@dataclass(frozen=True)
class Clinic:
    id: int
    name: str
    timezone: str
    doctors: dict[str, Doctor]  # display name -> Doctor
    policy_note: str = ""
    window_days: int = 30  # the farthest day a caller may book
    min_lead_minutes: int = 15  # a slot must start at least this long from now
    opens: time | None = None  # earliest doctor shift start and latest end, from the schedule rows:
    closes: time | None = None  # they tell "1" (1 PM) from 1 AM when the caller gives no AM/PM

    @property
    def specialties(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(d.specialty for d in self.doctors.values()))

    def doctors_in(self, specialty: str) -> list[Doctor]:
        return [d for d in self.doctors.values() if d.specialty == specialty]

    def by_id(self, doctor_id: int) -> Doctor:
        return next(d for d in self.doctors.values() if d.id == doctor_id)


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


async def load_clinic(db: asyncpg.Connection | asyncpg.Pool) -> Clinic:
    """The first clinic and its doctors. All of it is data, none of it is code."""
    c = await db.fetchrow("SELECT * FROM clinics ORDER BY id LIMIT 1", timeout=DB_TIMEOUT_S)
    if c is None:
        raise RuntimeError("no clinic in the database; run the seed script")
    docs = await db.fetch(
        "SELECT * FROM doctors WHERE clinic_id = $1 ORDER BY id", c["id"], timeout=DB_TIMEOUT_S
    )
    hours = await db.fetch(
        "SELECT d.name AS doctor, s.weekday, s.start_time, s.end_time FROM doctor_schedules s"
        " JOIN doctors d ON d.id = s.doctor_id WHERE d.clinic_id = $1"
        " ORDER BY d.id, s.start_time, s.weekday", c["id"], timeout=DB_TIMEOUT_S,
    )  # fmt: skip
    words = weekly_hours(hours)
    return Clinic(
        c["id"], c["name"], c["timezone"],
        {r["name"]: Doctor(r["id"], r["name"], r["specialty"], r["consultation_fee_inr"],
                           tuple(r["treated_conditions"]), r["pronouns"] or "",
                           r["qualifications"] or "", words.get(r["name"], ""))
         for r in docs},
        c["policy_note"] or "", c["window_days"], c["min_lead_minutes"],
        min((r["start_time"] for r in hours), default=None),
        max((r["end_time"] for r in hours), default=None),
    )  # fmt: skip


WORD_ENDINGS = ("iness", "ness", "ing", "ies", "s", "y")  # itchiness/itching/itchy -> itch


def _stems(text: str) -> str:
    """ " itch skin " for "Itchy skin!": whole words with one common ending removed, so a tag
    matches the caller's form of a word. Short words are left alone (gums -> gum, gas stays)."""
    out = []
    for w in re.findall(r"[a-z0-9]+", text.lower()):
        end = next((e for e in WORD_ENDINGS if w.endswith(e) and len(w) - len(e) >= 3), "")
        out.append(w[: len(w) - len(end)] if end else w)
    return " " + " ".join(out) + " "


def _tie_words(clinic: Clinic, specialty: str, shared: set[str]) -> set[str]:
    """Words that can settle a tie for this specialty (D-063): its name, its one-word tags, and
    the words its tags pair with the shared one ("itchy SCALP", "HEAD itching"). Filler inside
    other tags ("athlete's" -> "s", "split ends" -> "end") never settles a tie."""
    words = set(_stems(specialty).split())
    for d in clinic.doctors_in(specialty):
        for tag in d.conditions:
            stems = _stems(tag).split()
            if len(stems) == 1 or shared & set(stems):
                words.update(stems)
    return words


def route_condition(clinic: Clinic, said: str) -> tuple[str | None, list[str]]:
    """Which specialty treats what the caller described? Deterministic: the specialty whose
    condition tags match the most words wins; a tie, or no match, returns (None, specialties
    that matched) so the agent asks instead of guessing. Whole tags only, compared by word stem
    (D-053): "itchiness" finds the tag "itch", but "pain" alone never finds "tooth pain"."""
    text = _stems(said)
    score: dict[str, int] = {}
    hit: dict[str, set[str]] = {}  # the stemmed words of every tag that matched, per specialty
    for d in clinic.doctors.values():
        for tag in d.conditions:
            if _stems(tag) in text:
                score[d.specialty] = max(score.get(d.specialty, 0), len(tag))
                hit.setdefault(d.specialty, set()).update(_stems(tag).split())
    if not score:
        return None, []
    best = max(score.values())
    winners = [s for s, v in score.items() if v == best]
    if len(winners) > 1:  # a tie the caller settled: "itching on my SKIN", "on my SCALP"
        shared = set.intersection(*(hit[s] for s in winners))  # "itch"
        vocab = {s: _tie_words(clinic, s, shared) for s in winners}
        said = set(text.split())
        own = [s for s in winners  # a word the caller said that only this specialty's data uses
               if said & (vocab[s] - set().union(*(vocab[o] for o in winners if o != s)))]
        winners = own if len(own) == 1 else winners
    return (winners[0] if len(winners) == 1 else None), sorted(score)
