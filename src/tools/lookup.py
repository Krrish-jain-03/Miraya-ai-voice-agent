"""Read-only lookups for the voice tools: what the caller said, turned into dates, times and
doctors, and the spoken text of availability and appointments. No raw rows reach the model."""

import calendar
import re
from datetime import UTC, date, datetime, time, timedelta

from tools.availability import diagnose
from tools.booking import find_appointments, patient_clash
from tools.clinic import (  # noqa: F401  (re-exported: the tools import them from here)
    Clinic,
    Doctor,
    load_clinic,
    route_condition,
    say_date,
    say_time,
)


def resolve(options: dict, name: str, kind: str) -> str:
    """Display name for what the caller said: exact (any case), else the one name containing it."""
    wanted = name.strip().lower()
    hits = [k for k in options if k.lower() == wanted]
    hits = hits or [k for k in options if wanted and wanted in k.lower()]
    words = [w for w in re.findall(r"[a-z]+", wanted) if w not in ("dr", "doctor")]
    hits = hits or [
        k for k in options if words and set(words) <= set(re.findall(r"[a-z]+", k.lower()))
    ]
    if len(hits) != 1:
        raise ValueError(f"No single {kind} matches '{name}'. Valid {kind}s: {', '.join(options)}.")
    return hits[0]


WEEKDAYS = {n.lower(): i for i in range(7) for n in (calendar.day_name[i], calendar.day_abbr[i])}
MONTHS = {
    n.lower(): i for i in range(1, 13) for n in (calendar.month_name[i], calendar.month_abbr[i])
}
# D-067: the time is its own argument, so a part of the day in the day phrase is filler.
FILLER_WORDS = {"on", "the", "this", "next", "coming", "upcoming", "of",
                "morning", "afternoon", "evening", "night"}  # fmt: skip
DAY_HELP = "I could not understand that day. Ask which day, e.g. Monday, tomorrow or the 15th."
ORDINAL_WORDS = {w: i for i, w in enumerate(
    "first second third fourth fifth sixth seventh eighth ninth tenth eleventh twelfth "
    "thirteenth fourteenth fifteenth sixteenth seventeenth eighteenth nineteenth twentieth"
    .split(), 1)} | {"thirtieth": 30}  # fmt: skip
TENS = {"twenty": 20, "thirty": 30}


def _ordinal_words(words: list[str]) -> list[str]:
    """ "the twenty first" -> ["the", "21"]: ordinal words become the digits parse_day reads."""
    out: list[str] = []
    for w in words:
        n = ORDINAL_WORDS.get(w)
        if n and n < 10 and out and out[-1] in TENS:
            out[-1] = str(TENS[out[-1]] + n)
        else:
            out.append(str(n) if n else w)
    return out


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

    Understands 2026-12-15, today, tomorrow, monday, the 15th, 15 december, dec 15th, and
    (D-067) a part of the day ("tomorrow evening"), ordinal words ("the twenty first"), and
    "monday next week", and (D-083) a weekday with its date. "next week" alone names no day,
    so it is asked again.
    """
    try:
        return date.fromisoformat(text.strip())
    except ValueError:
        pass
    words = _ordinal_words(re.sub(r"[,.\-]", " ", text.lower()).split())
    next_week = False
    if "week" in words:  # "monday next week", "thursday this week"
        i = words.index("week")
        if i == 0 or words[i - 1] not in ("next", "this"):
            raise ValueError(DAY_HELP)
        next_week = words[i - 1] == "next"
        del words[i - 1 : i + 1]
    words = [w for w in words if w not in FILLER_WORDS]
    phrase = " ".join(words)
    offsets = {"today": 0, "tonight": 0, "tomorrow": 1, "day after tomorrow": 2}
    if phrase in offsets and not next_week:
        return today + timedelta(offsets[phrase])
    if len(words) == 1 and words[0] in WEEKDAYS:  # today counts if it is that weekday
        if next_week:  # the Monday after this week, then that weekday
            return today + timedelta(7 - today.weekday() + WEEKDAYS[words[0]])
        return today + timedelta((WEEKDAYS[words[0]] - today.weekday()) % 7)
    if next_week:
        raise ValueError(DAY_HELP)
    ordinal = re.compile(r"\d{1,2}(st|nd|rd|th)?")
    numbers = [int(re.sub(r"\D", "", w)) for w in words if ordinal.fullmatch(w)]
    month = next((MONTHS[w] for w in words if w in MONTHS), None)
    named = [w for w in words if w in WEEKDAYS]  # D-083: "monday the 21st", "monday 21 december"
    if len(numbers) == 1 and len(named) < 2 and len(words) == 1 + (month is not None) + len(named):
        day = _upcoming(today, numbers[0], month)
        if named and day.weekday() != WEEKDAYS[named[0]]:  # never guess which half is wrong
            raise ValueError(f"{say_date(day)} is not a {named[0].capitalize()}. Ask the caller "
                             "which day they mean.")  # fmt: skip
        return day
    raise ValueError(DAY_HELP)


TIME_HELP = "I could not understand that time. Ask the caller again what time they would like."


AMPM_HELP = "That time could be AM or PM. Ask the caller: AM or PM?"
NUMBER_WORDS = {w: i for i, w in enumerate(
    "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen "
    "fifteen sixteen seventeen eighteen nineteen".split())} | {
    "oh": 0, "twenty": 20, "thirty": 30, "forty": 40, "fifty": 50}  # fmt: skip
DAY_PARTS = {"am": "am", "morning": "am", "pm": "pm", "afternoon": "pm", "evening": "pm",
             "night": "pm", "tonight": "pm", "noon": "pm", "midday": "pm"}  # fmt: skip
TIME_FILLER = {"in", "the", "at", "around", "about", "oclock", "o", "clock", "sharp", "by"}
DIGIT_TIME = re.compile(r"(\d{1,2})(?::(\d{2}))?\s*([ap])?\.?m?\.?")


def spoken_time(text: str) -> str:
    """ "eleven in the morning", "half past 5 in the evening", "quarter to 2", "noon" -> "11:00 am",
    "5:30 pm", "1:45", "12:00 pm" (live call 2026-12-06: the caller was asked to say "11 AM").
    Digit forms pass through unchanged; an unknown word means the time was not understood."""
    t = text.strip().lower()
    if DIGIT_TIME.fullmatch(t):
        return t
    t = re.sub(r"\b([ap])\.\s?m\.?", r"\1m", t).replace("o'clock", " ")
    nums, part, offset = [], "", None  # offset: minutes for half/quarter past, -15 for quarter to
    words = re.findall(r"\d{1,2}:\d{2}|\d+|[a-z]+", t)
    for i, w in enumerate(words):
        if w in ("noon", "midday") and not nums:  # after a number it only means PM (D-057):
            nums = [12]  # "1 30 in the noon" was read as 12:00
        if w in DAY_PARTS:
            part = DAY_PARTS[w]
        elif ":" in w:
            nums += [int(x) for x in w.split(":")]
        elif w.isdigit():
            nums.append(int(w))
        elif w in NUMBER_WORDS:
            n = NUMBER_WORDS[w]  # "forty five": a tens word joins the unit that follows it
            if nums and nums[-1] in (20, 30, 40, 50) and n < 10 and words[i - 1] != "past":
                nums[-1] += n
            else:
                nums.append(n)
        elif w == "half" or w == "quarter":
            offset = 30 if w == "half" else 15
        elif w == "to" and offset == 15:
            offset = -15
        elif w not in TIME_FILLER and w != "past":
            raise ValueError(TIME_HELP)
    if offset is not None and len(nums) == 1:
        hour, minute = (nums[0], offset) if offset > 0 else ((nums[0] - 2) % 12 + 1, 45)
    elif len(nums) in (1, 2) and offset is None:
        hour, minute = nums[0], nums[1] if len(nums) == 2 else 0
    else:
        raise ValueError(TIME_HELP)
    return f"{hour}:{minute:02d} {part}".strip()


def parse_time(text: str, clinic: Clinic | None = None) -> time:
    """Accepts 10:00, 14:30, 10, 10 am, 2:30 pm. The read-back repeats it as AM/PM.

    A bare 1-12 has no AM/PM: it means the reading that falls inside the clinic's hours (a bare
    "1" was read as 1 AM and the caller heard "no slot at 1 PM"). Both fit: the caller is asked."""
    m = DIGIT_TIME.fullmatch(spoken_time(text))
    if not m:
        raise ValueError(TIME_HELP)
    hour, minute, half = int(m[1]), int(m[2] or 0), m[3]
    if half:
        hour = hour % 12 + (12 if half == "p" else 0)
    elif 1 <= hour <= 12 and clinic and clinic.opens and clinic.closes:
        fits = [t for t in (time(hour % 12, minute), time(hour % 12 + 12, minute))
                if clinic.opens <= t < clinic.closes]  # fmt: skip
        if len(fits) == 2:
            raise ValueError(AMPM_HELP)
        hour = (fits or [time(hour, minute)])[0].hour  # neither fits: "outside hours" says so
    if hour > 23 or minute > 59:
        raise ValueError(TIME_HELP)
    return time(hour, minute)


def resolve_doctor(clinic: Clinic, name: str) -> Doctor:
    """The doctor the caller named: exact (any case), else the one whose name contains it."""
    return clinic.doctors[resolve(clinic.doctors, name, "doctor")]


def resolve_specialty(clinic: Clinic, name: str) -> str:
    """ "dental", "Dental Consultation" and "a dental checkup" all mean Dental."""
    wanted = name.strip().lower()
    hits = [sp for sp in clinic.specialties if sp.lower() in wanted]
    if len(hits) != 1:
        valid = ", ".join(clinic.specialties)
        raise ValueError(f"No single specialty matches '{name}'. Valid specialties: {valid}.")
    return hits[0]


async def availability_text(
    db, clinic, specialty, day, doctor=None, now=None, at_time=None, phone=None
) -> str:
    """Can the caller have this? Always says why not and offers the nearest valid options.
    With a phone and a time, a clash with the same patient's own appointment is said first."""
    doc = resolve_doctor(clinic, doctor) if doctor else None
    spec = doc.specialty if doc else resolve_specialty(clinic, specialty)
    when = parse_time(at_time, clinic) if at_time else None
    if phone and when and (clash := await patient_clash(db, phone, day, when)):
        return f"{clash} If the new booking is for a different person, carry on."  # no name yet
    result = await diagnose(db, clinic, day, when, spec, doc, now or datetime.now(UTC))
    return result.text()


async def appointments_text(db, clinic, phone, day=None, booking_code=None) -> str:
    """This phone's booked appointments. Unknown phone and none look identical."""
    found = await find_appointments(db, phone, day, booking_code)
    if not found:
        return "No booked appointments found for that phone number."
    return "; ".join(
        f"{a.specialty} with {a.doctor} on {say_date(a.day)} at {say_time(a.start)}"
        f" (booking code {a.booking_code})"
        for a in found
    )
