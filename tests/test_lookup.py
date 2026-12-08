"""Clinic loading, name matching, what the caller said turned into dates, times and specialties,
and the deterministic condition routing. No LLM, real database where it matters."""

from datetime import date, datetime, time

import pytest
from dbutil import NOW, jan, run_db, seeded_schema

from tools.clinic import Clinic, route_condition, weekly_hours
from tools.lookup import (
    appointments_text,
    availability_text,
    parse_day,
    parse_time,
    resolve,
    resolve_doctor,
    resolve_specialty,
    say_date,
    say_time,
)

JOSHI = "Dr. Priya Joshi"
MONDAY = jan(6)


@pytest.fixture(scope="module")
def db():
    yield from seeded_schema()


def test_the_clinic_is_loaded_from_rows(db):
    clinic = run_db(db, _clinic)
    assert clinic.name == "Miraya Clinic" and clinic.timezone == "Asia/Kolkata"
    assert (clinic.window_days, clinic.min_lead_minutes) == (30, 15)
    assert clinic.specialties == ("Dental", "Skin", "Hair")
    joshi = clinic.doctors[JOSHI]
    assert (joshi.specialty, joshi.fee, joshi.pronouns) == ("Dental", 500, "she/her")
    assert joshi.hours == "Monday to Saturday, 10:00 AM to 2:00 PM"
    assert clinic.doctors["Dr. Ananya Singh"].hours == (
        "Monday to Saturday, 12:00 PM to 2:00 PM and 5:00 PM to 8:00 PM"
    )
    assert {d.fee for d in clinic.doctors_in("Dental")} == {500}
    assert clinic.doctors["Dr. Varun Kumar"].fee == 300
    assert "Procedures" in clinic.policy_note and "closed on Sundays" in clinic.policy_note


async def _clinic(c, clinic):
    return clinic


@pytest.mark.parametrize(
    ("said", "expected"),
    [
        ("joshi", JOSHI),
        ("PRIYA", JOSHI),
        ("dr. rohan sharma", "Dr. Rohan Sharma"),
        ("singh", "Dr. Ananya Singh"),
    ],
)
def test_resolve_matches_loosely(said, expected):
    options = {JOSHI: 1, "Dr. Rohan Sharma": 2, "Dr. Ananya Singh": 3, "Dr. Varun Kumar": 4}
    assert resolve(options, said, "thing") == expected


@pytest.mark.parametrize("said", ["", "x-ray", "dr."])  # empty, no match, matches two
def test_resolve_refuses_to_guess(said):
    options = {"Dr. Anita": 1, "Dr. Rohan": 2, "ECG": 3}
    with pytest.raises(ValueError, match="Valid things: Dr. Anita, Dr. Rohan, ECG"):
        resolve(options, said, "thing")


TODAY = date(2026, 11, 29)  # a Sunday


@pytest.mark.parametrize(
    ("said", "expected"),
    [
        ("monday", date(2026, 11, 30)), ("Monday", date(2026, 11, 30)),
        ("on monday", date(2026, 11, 30)), ("next monday", date(2026, 11, 30)),
        ("mon", date(2026, 11, 30)), ("sunday", date(2026, 11, 29)),  # today counts
        ("friday", date(2026, 12, 4)),
        ("today", date(2026, 11, 29)), ("tomorrow", date(2026, 11, 30)),
        ("day after tomorrow", date(2026, 12, 1)),
        ("the 15th", date(2026, 12, 15)),  # 15th already passed this month: next month
        ("30", date(2026, 11, 30)), ("29th", date(2026, 11, 29)),
        ("31st", date(2026, 12, 31)),  # November has no 31st
        ("15 december", date(2026, 12, 15)), ("dec 15th", date(2026, 12, 15)),
        ("5 January", date(2027, 1, 5)), ("28 november", date(2027, 11, 28)),  # passed: next year
        ("2026-12-15", date(2026, 12, 15)), (" 2031-01-06 ", date(2031, 1, 6)),
    ],
)  # fmt: skip
def test_days_are_understood_the_way_callers_say_them(said, expected):
    assert parse_day(said, TODAY) == expected


@pytest.mark.parametrize("said", ["", "sometime", "monday tuesday", "32", "0", "31 february"])
def test_unclear_days_ask_the_caller_which_day_not_for_a_format(said):
    with pytest.raises(ValueError, match="Ask which day, e.g. Monday, tomorrow or the 15th"):
        parse_day(said, TODAY)


def test_dates_and_times_are_spoken_naturally():
    assert say_date(MONDAY) == "Monday 6 January"
    spoken = [say_time(datetime(2031, 1, 6, h, m)) for h, m in [(0, 5), (9, 0), (12, 30), (18, 45)]]
    assert spoken == ["12:05 AM", "9:00 AM", "12:30 PM", "6:45 PM"]
    assert say_time(time(17, 15)) == "5:15 PM"


@pytest.mark.parametrize(
    ("said", "expected"),
    [("10", time(10)), ("10 am", time(10)), ("5:30 pm", time(17, 30)), ("17:45", time(17, 45)),
     ("12 pm", time(12)), ("12 am", time(0))],
)  # fmt: skip
def test_times_are_understood(said, expected):
    assert parse_time(said) == expected


def _open_10_to_8():
    return Clinic(1, "C", "Asia/Kolkata", {}, opens=time(10), closes=time(20))


@pytest.mark.parametrize(
    ("said", "expected"),
    [("1", time(13)), ("1:00", time(13)), ("5:30", time(17, 30)), ("10", time(10)),
     ("12", time(12)), ("9", time(9)), ("1 am", time(1)), ("13:00", time(13))],
)  # fmt: skip
def test_a_bare_hour_means_the_reading_inside_clinic_hours(said, expected):
    """Live call 2026-12-06: "1" became 1:00 AM and the caller heard "no slot at 1 PM"."""
    assert parse_time(said, _open_10_to_8()) == expected  # "9": neither fits, stays 9 AM


def test_a_bare_hour_that_fits_both_ways_asks_am_or_pm():
    all_day = Clinic(1, "C", "Asia/Kolkata", {}, opens=time(0), closes=time(23, 59))
    with pytest.raises(ValueError, match="AM or PM"):
        parse_time("1", all_day)


@pytest.mark.parametrize("said", ["", "noon-ish", "25:00", "10:75"])
def test_unclear_times_ask_again_without_demanding_a_format(said):
    with pytest.raises(ValueError, match="could not understand that time"):
        parse_time(said)


def test_a_specialty_is_found_from_loose_words(db):
    clinic = run_db(db, _clinic)
    assert [resolve_specialty(clinic, s) for s in
            ("dental", "Dental Consultation", "a skin consultation", "HAIR")] == [
        "Dental", "Dental", "Skin", "Hair"]  # fmt: skip
    with pytest.raises(ValueError, match="Valid specialties: Dental, Skin, Hair"):
        resolve_specialty(clinic, "cardiology")
    assert resolve_doctor(clinic, "singh").name == "Dr. Ananya Singh"


@pytest.mark.parametrize(
    ("said", "specialty"),
    [
        ("I have a toothache", "Dental"), ("I have bleeding gums", "Dental"),
        ("dandruff and itchy scalp", "Hair"), ("scalp itching since a month", "Hair"),
        ("hair fall", "Hair"), ("I have acne on my face", "Skin"), ("facial acne", "Skin"),
        ("a rash on my arm", "Skin"), ("skin allergy", "Skin"),
        ("itchy scalp and a rash", "Hair"),  # the longer, more specific match wins
        # D-037: a procedure names its specialty, so the agent offers that consultation
        ("I want to book a root canal on tuesday", "Dental"), ("I need PRP", "Hair"),
        ("a chemical peel", "Skin"), ("laser for my pigmentation", "Skin"),
        ("my knee hurts", None), ("", None),
        # D-061, live call 2026-12-08: "baldness in my hair" matched nothing, so the agent
        # asked which consultation. Everyday words and the body part now route.
        ("i am feeling baldness in my hair", "Hair"), ("I am going bald", "Hair"),
        ("my hairline is receding", "Hair"), ("my hair is turning grey early", "Hair"),
        ("something wrong with my hair", "Hair"), ("my kid has lice", "Hair"),
        ("my teeth hurt when I drink cold water", "Dental"), ("my tooth is shaking", "Dental"),
        ("bad breath", "Dental"), ("I need a filling", "Dental"), ("daant dard", "Dental"),
        ("dark spots on my face", "Skin"), ("my skin is very dry", "Skin"),
        ("I have a wart", "Skin"), ("ringworm on my leg", "Skin"),
        ("I want laser hair removal", "Skin"),  # the longer tag beats "hair"
        ("blackhead extraction", "Skin"),  # no bare "extraction" tag sends this to Dental
    ],
)  # fmt: skip
def test_conditions_are_routed_by_code_not_by_the_model(db, said, specialty):
    clinic = run_db(db, _clinic)
    assert route_condition(clinic, said)[0] == specialty


def test_equal_matches_in_two_specialties_make_the_agent_ask_not_guess(db):
    clinic = run_db(db, _clinic)
    assert route_condition(clinic, "scaling and pimples") == (None, ["Dental", "Skin"])
    assert route_condition(clinic, "acne and hair fall")[0] == "Hair"  # the longer match wins


def test_the_spoken_availability_leads_with_a_result_code_and_never_guesses(db):
    async def fn(c, clinic):
        return (await availability_text(c, clinic, "Hair", MONDAY, None, NOW, "11:00 am"),
                await availability_text(c, clinic, "Dental", MONDAY, None, NOW, "11:00 am"),
                await availability_text(c, clinic, "Dental", MONDAY, "Dr. Rohan", NOW))  # fmt: skip

    hair, dental, rohan = run_db(db, fn)
    assert hair.startswith("Result: service_unavailable_in_shift.") and "5:00 PM" in hair
    assert dental.startswith("Result: available.") and "Dr. Priya Joshi at 11:00 AM" in dental
    assert rohan.startswith("Result: available.") and "Dr. Rohan Sharma at 5:00 PM" in rohan


def test_appointments_text_names_the_booking_code_and_hides_other_phones(db):
    from tools.booking import book

    async def fn(c, clinic):
        joshi = clinic.doctors[JOSHI]
        r = await book(c, clinic, joshi.id, MONDAY, time(11, 0), "Asha", "9876500001", NOW)
        return (
            r.booking_code,
            await appointments_text(c, clinic, "9876500001", MONDAY),
            await appointments_text(c, clinic, "9876500002", MONDAY),
            await appointments_text(c, clinic, "9876500001", None, r.booking_code.lower()),
        )

    code, mine, other, by_code = run_db(db, fn)
    assert (
        f"Dental with Dr. Priya Joshi on Monday 6 January at 11:00 AM (booking code {code})" == mine
    )
    assert other == "No booked appointments found for that phone number." and by_code == mine


def test_working_hours_are_put_in_words():
    rows = [{"doctor": "Dr. A", "weekday": d, "start_time": time(8), "end_time": time(11)}
            for d in range(6)] + [
           {"doctor": "Dr. B", "weekday": d, "start_time": time(16), "end_time": time(19, 30)}
            for d in (0, 2)]  # fmt: skip
    assert weekly_hours(rows) == {
        "Dr. A": "Monday to Saturday, 8:00 AM to 11:00 AM",
        "Dr. B": "Monday, Wednesday, 4:00 PM to 7:30 PM",
    }


@pytest.mark.parametrize(
    ("said", "expected"),
    [("eleven in the morning", time(11)), ("11 in the morning", time(11)),
     ("at 11 a.m.", time(11)), ("half past five in the evening", time(17, 30)),
     ("quarter past ten", time(10, 15)), ("quarter to two in the afternoon", time(13, 45)),
     ("quarter to one", time(12, 45)), ("noon", time(12)), ("eleven thirty", time(11, 30)),
     ("five forty five pm", time(17, 45)), ("twelve thirty in the afternoon", time(12, 30)),
     ("two o'clock", time(14)), ("around 4 in the evening", time(16)), ("11 30", time(11, 30)),
     ("1 30 in the noon", time(13, 30)), ("1:30 noon", time(13, 30)),  # D-057: was 12:00
     ("twelve noon", time(12)), ("at midday", time(12))],
)  # fmt: skip
def test_spoken_times_are_understood_without_asking_for_a_format(said, expected):
    """Live call 2026-12-06: "eleven in the morning" made the agent ask the caller to say 11 AM."""
    assert parse_time(said, _open_10_to_8()) == expected


@pytest.mark.parametrize("said", ["the morning", "nine eight seven", "eleven or twelve", "soon"])
def test_spoken_times_that_are_not_one_time_are_still_asked_again(said):
    with pytest.raises(ValueError, match="could not understand that time"):
        parse_time(said, _open_10_to_8())


@pytest.mark.parametrize(
    ("said", "specialty", "matched"),
    [("I have itchiness", None, ["Hair", "Skin"]),  # skin or scalp: the agent asks which
     ("itching on my skin", "Skin", ["Hair", "Skin"]),  # "itch" ties, "skin" settles it
     ("my scalp is itching a lot", "Hair", ["Hair", "Skin"]),  # only Hair's data says scalp
     ("too many pimple", "Skin", ["Skin"]), ("cavities in two teeth", "Dental", ["Dental"]),
     ("I have piles", None, []), ("back pain", None, [])],  # "pain" alone is not "tooth pain"
)  # fmt: skip
def test_word_forms_match_whole_tags_but_never_a_part_of_one(db, said, specialty, matched):
    """Live call 2026-12-06: "itchiness" matched nothing, and the agent sent the caller to the
    front desk (D-053)."""
    clinic = run_db(db, _clinic)
    assert route_condition(clinic, said) == (specialty, matched)
