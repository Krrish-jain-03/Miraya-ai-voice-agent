"""prepare -> execute for booking, cancelling and rescheduling (Turn 5b). Real DB, no LLM."""

import asyncio
import re
from datetime import UTC, date, datetime, timedelta, timezone

import pytest
from dbutil import FakePool, seeded_schema

from tools.actions import (
    MAX_ATTEMPTS,
    PENDING_TTL_S,
    PendingAction,
    execute,
    parse_time,
    prepare_booking,
    prepare_cancel,
    prepare_reschedule,
    spoken_phone,
)
from tools.lookup import load_clinic

IST = timezone(timedelta(hours=5, minutes=30))
ASHA, BOB = "98765 43210", "9123456780"


def d(day):
    return date(2031, 1, day)  # Jan 2031: Mon 6/13/20/27; Sharma works Mon-Sat 08-11


@pytest.fixture(scope="module")
def db():
    yield from seeded_schema()


def run(db, fn, pool=None):
    """Run fn(pool, clinic) against the test schema."""

    async def go():
        p = pool or FakePool(db["schema"])
        try:
            return await fn(p, await load_clinic(p))
        finally:
            await p.close()

    return asyncio.run(go())


def count(db, where="true"):
    return run(db, lambda p, c: p.fetchval(f"SELECT count(*) FROM appointments WHERE {where}"))


def reference(text: str) -> int:
    return int(re.search(r"Reference number (\d+)", text).group(1))


def booked(db, day, at, phone=ASHA, name="Asha Rao", doctor="sharma", service="consultation"):
    """Prepare + execute a booking; returns the reference number from the confirmation."""

    async def go(p, c):
        pending = await prepare_booking(p, c, service, doctor, day, at, name, phone)
        return (await execute(p, c, pending)).text

    return reference(run(db, go))


def test_prepare_booking_reads_back_everything_and_writes_nothing(db):
    before = count(db)
    p = run(db, lambda p, c: prepare_booking(p, c, "blood test", "sharma", d(6), "9:00",
                                             "Asha Rao", ASHA))  # fmt: skip
    assert p.kind == "book" and p.phone == "+919876543210"
    assert p.readback == (
        "Blood Test with Dr. Anita Sharma on Monday 6 January at 9:00 AM for Asha Rao, "
        "phone number 9 8 7 6 5 4 3 2 1 0"
    )
    assert count(db) == before  # preparing writes nothing


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"service": "x-ray"}, "Valid services"),
        ({"doctor": "nobody"}, "Valid doctors"),
        ({"at": "banana"}, "could not understand that time"),
        ({"name": "  "}, "name is needed"),
        ({"phone": "123"}, "not valid"),
        ({"at": "09:07"}, "is not free"),  # off the 5-minute grid
        ({"service": "ultrasound"}, "is not free"),  # Sharma does not offer it
        ({"now": datetime(2031, 1, 10, tzinfo=IST)}, "already passed"),
    ],
)
def test_prepare_booking_refuses_unusable_requests_with_a_speakable_reason(db, kwargs, message):
    args = {"service": "consultation", "doctor": "sharma", "at": "09:00", "name": "Asha",
            "phone": ASHA, "now": None} | kwargs  # fmt: skip
    before = count(db)
    with pytest.raises(ValueError, match=message):
        run(db, lambda p, c: prepare_booking(p, c, args["service"], args["doctor"], d(6),
                                             args["at"], args["name"], args["phone"],
                                             args["now"]))  # fmt: skip
    assert count(db) == before


def test_a_taken_time_names_alternatives(db):
    booked(db, d(7), "10:00")
    with pytest.raises(ValueError, match="not free.*Free General Consultation times"):
        run(db, lambda p, c: prepare_booking(p, c, "consultation", "sharma", d(7), "10:00",
                                             "Bob", BOB))  # fmt: skip


def test_execute_writes_exactly_what_was_read_back(db):
    async def go(p, c):
        pending = await prepare_booking(p, c, "consultation", "mehta", d(13), "12:20",
                                        "Asha Rao", ASHA)  # fmt: skip
        out = await execute(p, c, pending)
        row = await p.fetchrow("SELECT * FROM appointments WHERE start_time = $1", pending.start)
        return pending, out, row

    pending, out, row = run(db, go)
    assert out.done and out.text.startswith("Confirmed: the appointment is booked. Reference")
    assert row["practitioner_id"] == pending.practitioner_id
    assert row["service_id"] == pending.service_id
    assert (row["patient_name"], row["patient_phone"]) == ("Asha Rao", "+919876543210")


def test_a_retry_after_a_lost_reply_cannot_double_book(db):
    async def go(p, c):
        pending = await prepare_booking(p, c, "consultation", "sharma", d(14), "09:00",
                                        "Asha Rao", ASHA)  # fmt: skip
        first = await execute(p, c, pending)
        again = await execute(p, c, pending)  # the caller never heard the first answer
        return first, again

    first, again = run(db, go)
    assert reference(first.text) == reference(again.text) and "Confirmed" in again.text
    assert count(db, "start_time = '2031-01-14 09:00+05:30'") == 1


def test_an_unreachable_database_keeps_the_action_pending_then_gives_up(db):
    async def go(p, c):
        pending = await prepare_booking(p, c, "consultation", "sharma", d(15), "09:00",
                                        "Asha Rao", ASHA)  # fmt: skip
        flaky = FakePool(db["schema"], fail_first=1)
        try:
            first = await execute(flaky, c, pending)
            second = await execute(flaky, c, pending)  # connection is back
        finally:
            await flaky.close()
        return first, second

    first, second = run(db, go)
    assert not first.done and "Do NOT say it is done" in first.text
    assert second.done and "Confirmed" in second.text
    assert count(db, "start_time = '2031-01-15 09:00+05:30'") == 1


def test_it_stops_retrying_after_max_attempts_and_never_claims_success(db):
    async def go(p, c):
        pending = await prepare_booking(p, c, "consultation", "sharma", d(15), "10:00",
                                        "Asha Rao", ASHA)  # fmt: skip
        dead = FakePool(db["schema"], fail_always=True)
        return [await execute(dead, c, pending) for _ in range(MAX_ATTEMPTS)]

    outs = run(db, go)
    assert [o.done for o in outs] == [False] * (MAX_ATTEMPTS - 1) + [True]
    assert all("Confirmed" not in o.text for o in outs) and "call back" in outs[-1].text
    assert count(db, "start_time = '2031-01-15 10:00+05:30'") == 0


def test_a_slot_taken_between_prepare_and_confirm_is_reported_not_overwritten(db):
    async def go(p, c):
        mine = await prepare_booking(p, c, "consultation", "sharma", d(20), "09:00",
                                     "Asha Rao", ASHA)  # fmt: skip
        theirs = await prepare_booking(p, c, "consultation", "sharma", d(20), "09:00", "Bob", BOB)
        await execute(p, c, theirs)  # Bob confirms first
        return await execute(p, c, mine)

    out = run(db, go)
    assert out.done and "just taken" in out.text and "Nearby free times" in out.text
    assert count(db, "start_time = '2031-01-20 09:00+05:30'") == 1


def test_cancel_needs_the_right_phone_and_says_the_same_thing_for_a_wrong_id(db):
    ref = booked(db, d(21), "09:00")
    for appt, phone in [(ref, BOB), (999_999, ASHA)]:
        with pytest.raises(ValueError, match="No booked appointment matches"):
            run(db, lambda p, c, a=appt, ph=phone: prepare_cancel(p, c, a, ph))
    assert count(db, "start_time = '2031-01-21 09:00+05:30' AND status = 'booked'") == 1


def test_cancel_reads_back_then_cancels_and_a_repeat_is_harmless(db):
    ref = booked(db, d(22), "09:00")

    async def go(p, c):
        pending = await prepare_cancel(p, c, ref, ASHA)
        return pending, await execute(p, c, pending), await execute(p, c, pending)

    pending, first, second = run(db, go)
    assert pending.readback == (
        "cancel the General Consultation with Dr. Anita Sharma on Wednesday 22 January at "
        "9:00 AM, for phone number 9 8 7 6 5 4 3 2 1 0"
    )
    assert "Confirmed: the appointment is cancelled" in first.text
    assert "already cancelled" in second.text
    assert count(db, "start_time = '2031-01-22 09:00+05:30' AND status = 'booked'") == 0


def test_reschedule_reads_back_both_times_and_moves_the_appointment(db):
    ref = booked(db, d(23), "09:00")

    async def go(p, c):
        pending = await prepare_reschedule(p, c, ref, ASHA, d(23), "10:00")
        return pending, await execute(p, c, pending)

    pending, out = run(db, go)
    assert "move the General Consultation from" in pending.readback
    assert "at 9:00 AM to Dr. Anita Sharma on" in pending.readback
    assert "at 10:00 AM" in pending.readback
    assert "Confirmed: the appointment is moved" in out.text
    assert count(db, "start_time = '2031-01-23 09:00+05:30' AND status = 'booked'") == 0
    assert count(db, "start_time = '2031-01-23 10:00+05:30' AND status = 'booked'") == 1


def test_reschedule_refuses_same_time_taken_time_and_wrong_phone(db):
    ref = booked(db, d(24), "09:00")
    booked(db, d(24), "10:00", phone=BOB, name="Bob")
    cases = [
        ((ref, ASHA, "09:00"), "already at that time"),
        ((ref, ASHA, "10:00"), "not free"),
        ((ref, BOB, "11:00"), "No booked appointment matches"),
    ]
    for (appt, phone, at), message in cases:
        with pytest.raises(ValueError, match=message):
            run(db, lambda p, c, a=appt, ph=phone, t=at: prepare_reschedule(p, c, a, ph, d(24), t))
    assert count(db, "start_time = '2031-01-24 09:00+05:30' AND status = 'booked'") == 1


def test_a_pending_action_expires():
    p = PendingAction("cancel", "x", "+919876543210")
    assert not p.expired(now=p.created + PENDING_TTL_S - 1)
    assert p.expired(now=p.created + PENDING_TTL_S + 1)


@pytest.mark.parametrize(
    ("said", "expected"),
    [("10:00", (10, 0)), ("10", (10, 0)), ("10 am", (10, 0)), ("2:30 pm", (14, 30)),
     ("2:30PM", (14, 30)), ("14:30", (14, 30)), ("12 am", (0, 0)), ("12 pm", (12, 0)),
     ("9:05 a.m.", (9, 5)), (" 9:00 ", (9, 0))],
)  # fmt: skip
def test_times_are_understood_the_way_callers_say_them(said, expected):
    t = parse_time(said)
    assert (t.hour, t.minute) == expected


@pytest.mark.parametrize("said", ["", "banana", "25:00", "10:75", "ten"])
def test_unclear_times_ask_again_without_demanding_a_format(said):
    with pytest.raises(ValueError, match="could not understand that time"):
        parse_time(said)


def test_phone_is_spoken_digit_by_digit():
    assert spoken_phone("+919876543210") == "9 8 7 6 5 4 3 2 1 0"


def test_the_doctor_is_chosen_when_only_one_offers_the_service(db):
    p = run(db, lambda p, c: prepare_booking(p, c, "ultrasound", None, d(14), "13:00",
                                             "Asha Rao", ASHA))  # fmt: skip
    assert "Ultrasound with Dr. Rohan Mehta" in p.readback


def test_the_only_doctor_free_at_that_time_is_chosen_without_asking(db):
    p = run(db, lambda p, c: prepare_booking(p, c, "blood test", None, d(21), "10:00",
                                             "Asha Rao", ASHA))  # fmt: skip
    assert "Blood Test with Dr. Anita Sharma" in p.readback  # Dr. Nair works evenings only


def test_the_caller_is_asked_which_doctor_when_several_are_free_at_that_time(db, monkeypatch):
    from tools import actions
    from tools.booking import Slot

    async def both_free(db, service_id, day, practitioner_id=None, earliest=None, **kw):
        at = datetime(2031, 1, 14, 3, 30, tzinfo=UTC)  # 9:00 AM in clinic time
        return [Slot(1, "Dr. Anita Sharma", at, at), Slot(3, "Dr. Priya Nair", at, at)]

    monkeypatch.setattr(actions, "find_free_slots", both_free)  # seed shifts never overlap
    with pytest.raises(ValueError, match="Which doctor.*Dr. Anita Sharma, Dr. Priya Nair"):
        run(db, lambda p, c: prepare_booking(p, c, "consultation", None, d(14), "09:00",
                                             "Asha Rao", ASHA))  # fmt: skip


def test_nobody_free_at_that_time_hears_the_nearest_free_times(db):
    with pytest.raises(ValueError, match="at 7:30 AM .* is not free. Nearest free times"):
        run(db, lambda p, c: prepare_booking(p, c, "consultation", None, d(14), "07:30",
                                             "Asha Rao", ASHA))  # fmt: skip
