"""Two-step changes: PREPARE validates and stores one action, EXECUTE performs exactly that.
Real database, fixed clock (NOW = Thursday 2 January 2031, 10:00 IST)."""

import asyncio
from datetime import time

import pytest
from dbutil import NOW, FakePool, jan, seeded_schema

from tools.actions import (
    GAVE_UP,
    UNKNOWN_OUTCOME,
    PendingAction,
    execute,
    prepare_booking,
    prepare_cancel,
    prepare_reschedule,
    spoken_code,
    spoken_phone,
)
from tools.booking import patient_clash
from tools.lookup import availability_text, load_clinic

MON, TUE = jan(6), jan(7)
ASHA, BALA = "98765 43210", "9876500002"


@pytest.fixture(scope="module")
def db():
    yield from seeded_schema()


def run(db, fn, pool=None):
    """fn(pool, clinic) against a clean schema; the pool is the production-shaped FakePool."""

    async def go():
        p = pool or FakePool(db["schema"])
        try:
            async with p.acquire() as c:
                await c.execute("DELETE FROM appointments")
                await c.execute("DELETE FROM patients")
            return await fn(p, await load_clinic(p))
        finally:
            await p.close()

    return asyncio.run(go())


async def booked(p, clinic, who="Joshi", day=MON, at="11:00", phone=ASHA, name="Asha Rao"):
    pending = await prepare_booking(p, clinic, "dental", who, day, at, name, phone, NOW)
    return await execute(p, clinic, pending, NOW)


def test_the_phone_and_the_code_are_spoken_digit_by_digit():
    assert spoken_phone("+919876543210") == "9 8 7 6 5 4 3 2 1 0"
    assert spoken_code("MRC-4821") == "M R C 4 8 2 1"


def test_a_booking_read_back_has_everything_but_never_the_fee(db):
    async def fn(p, clinic):
        return await prepare_booking(
            p, clinic, "dental", "joshi", MON, "11:15", "Asha Rao", ASHA, NOW
        )

    pending = run(db, fn)
    assert pending.readback == (
        "Dental consultation with Dr. Priya Joshi on Monday 6 January at 11:15 AM for Asha Rao, "
        "phone number 9 8 7 6 5 4 3 2 1 0")  # fmt: skip
    assert "rupees" not in pending.readback and "500" not in pending.readback
    assert pending.phone == "+919876543210"  # normalized, never the spoken form


def test_with_no_doctor_named_the_only_doctor_free_at_that_time_is_chosen(db):
    async def fn(p, clinic):
        morning = await prepare_booking(p, clinic, "Dental", None, MON, "11:00", "A", ASHA, NOW)
        evening = await prepare_booking(p, clinic, "Dental", None, MON, "6 pm", "A", ASHA, NOW)
        skin = await prepare_booking(p, clinic, "Skin", None, MON, "12:30", "A", ASHA, NOW)
        return morning.readback, evening.readback, skin.readback

    morning, evening, skin = run(db, fn)
    assert "Dr. Priya Joshi" in morning and "Dr. Rohan Sharma" in evening
    assert "Dr. Ananya Singh" in skin


def test_a_doctor_of_another_specialty_is_refused_by_name(db):
    async def fn(p, clinic):
        await prepare_booking(p, clinic, "Hair", "Dr. Singh", MON, "18:00", "A", ASHA, NOW)

    with pytest.raises(ValueError, match="Dr. Ananya Singh is a Skin doctor, not Hair.*Varun"):
        run(db, fn)


@pytest.mark.parametrize(
    ("args", "code"),
    [
        (("Dental", None, jan(12), "11:00"), "closed_sunday"),
        (("Dental", None, MON, "3 pm"), "lunch_break_14_to_17"),
        (("Dental", None, MON, "8 am"), "outside_clinic_hours"),
        (("Hair", None, MON, "11:00"), "service_unavailable_in_shift"),
        (("Dental", "Rohan", MON, "11:00"), "doctor_not_in_shift"),
        (("Dental", None, MON, "11:10"), "not_on_15_minute_grid"),
        (("Dental", None, jan(1), "11:00"), "date_in_past"),
    ],
)  # fmt: skip
def test_an_unavailable_request_explains_why_with_options_and_saves_nothing(db, args, code):
    async def fn(p, clinic):
        spec, doctor, day, at = args
        await prepare_booking(p, clinic, spec, doctor, day, at, "Asha", ASHA, NOW)

    with pytest.raises(ValueError, match=f"Result: {code}") as err:
        run(db, fn)
    assert "Nearest options" in str(err.value) and "Offer these" in str(err.value)


def test_bad_phone_and_missing_name_are_asked_for_again(db):
    async def fn(p, clinic):
        with pytest.raises(ValueError, match="phone number is not valid"):
            await prepare_booking(p, clinic, "Dental", "Joshi", MON, "11:00", "A", "123", NOW)
        with pytest.raises(ValueError, match="name is needed"):
            await prepare_booking(p, clinic, "Dental", "Joshi", MON, "11:00", " ", ASHA, NOW)

    run(db, fn)


def test_execute_books_and_the_outcome_speaks_the_code_only_after_a_verified_write(db):
    async def fn(p, clinic):
        out = await booked(p, clinic)
        row = await p.fetchrow("SELECT booking_code, quoted_fee_inr FROM appointments")
        return out, row

    out, row = run(db, fn)
    assert out.done and out.text.startswith(
        "Confirmed: the appointment is booked. Booking code M R C"
    )
    assert (
        out.text.endswith(spoken_code(row["booking_code"]) + ".") and row["quoted_fee_inr"] == 500
    )


def test_a_slot_taken_between_read_back_and_yes_is_reported_with_options(db):
    async def fn(p, clinic):
        mine = await prepare_booking(p, clinic, "Dental", "Joshi", MON, "11:00", "A", ASHA, NOW)
        await booked(p, clinic, phone=BALA, name="Bala")  # someone else says yes first
        return await execute(p, clinic, mine, NOW)

    out = run(db, fn)
    assert out.done and "that time was just taken" in out.text and "Nearest options" in out.text
    assert "Confirmed" not in out.text


def test_cancel_by_booking_code_needs_the_right_phone(db):
    async def fn(p, clinic):
        await booked(p, clinic)
        code = await p.fetchval("SELECT booking_code FROM appointments")
        with pytest.raises(ValueError, match="No booked appointment matches"):
            await prepare_cancel(p, clinic, code, BALA)  # someone else's phone
        pending = await prepare_cancel(p, clinic, code.lower(), ASHA)
        return pending, await execute(p, clinic, pending, NOW), await p.fetchval(
            "SELECT status FROM appointments")  # fmt: skip

    pending, out, status = run(db, fn)
    assert pending.readback.startswith(
        "cancel the Dental consultation with Dr. Priya Joshi on Monday"
    )
    assert out.text.startswith("Confirmed: the appointment is cancelled") and status == "cancelled"


def test_reschedule_reads_back_the_move_and_keeps_the_old_row_linked(db):
    async def fn(p, clinic):
        await booked(p, clinic)
        code = await p.fetchval("SELECT booking_code FROM appointments")
        pending = await prepare_reschedule(p, clinic, code, ASHA, TUE, "10:30", None, NOW)
        out = await execute(p, clinic, pending, NOW)
        rows = await p.fetch("SELECT status, rescheduled_from_id FROM appointments ORDER BY id")
        return pending, out, rows

    pending, out, rows = run(db, fn)
    assert pending.readback == (
        "move the Dental consultation from Monday 6 January at 11:00 AM to Dr. Priya Joshi on "
        "Tuesday 7 January at 10:30 AM, for phone number 9 8 7 6 5 4 3 2 1 0")  # fmt: skip
    assert out.text.startswith("Confirmed: the appointment is moved. Booking code M R C")
    assert [r["status"] for r in rows] == ["rescheduled", "booked"]
    assert rows[1]["rescheduled_from_id"] is not None


def test_reschedule_to_another_specialty_or_the_same_time_is_refused(db):
    async def fn(p, clinic):
        await booked(p, clinic)
        code = await p.fetchval("SELECT booking_code FROM appointments")
        with pytest.raises(
            ValueError, match="This is a Dental appointment; Dr. Ananya Singh is Skin"
        ):
            await prepare_reschedule(p, clinic, code, ASHA, MON, "18:00", "Singh", NOW)
        with pytest.raises(ValueError, match="already at that time"):
            await prepare_reschedule(p, clinic, code, ASHA, MON, "11:00", None, NOW)

    run(db, fn)


def test_a_lost_connection_keeps_the_action_pending_and_the_retry_cannot_double_book(db):
    async def fn(p, clinic):
        pending = await prepare_booking(p, clinic, "Dental", "Joshi", MON, "11:00", "A", ASHA, NOW)
        flaky = FakePool(db["schema"], fail_first=1)
        first = await execute(flaky, clinic, pending, NOW)
        second = await execute(flaky, clinic, pending, NOW)
        again = await execute(flaky, clinic, pending, NOW)  # a third identical attempt
        rows = await p.fetchval("SELECT count(*) FROM appointments")
        await flaky.close()
        return first, second, again, rows

    first, second, again, rows = run(db, fn)
    assert first.text == UNKNOWN_OUTCOME and not first.done
    assert second.done and second.text.startswith("Confirmed")
    assert again.text.startswith("Confirmed") and rows == 1  # the same booking, never a second


def test_after_three_failed_attempts_it_gives_up_plainly(db):
    async def fn(p, clinic):
        pending = await prepare_booking(p, clinic, "Dental", "Joshi", MON, "11:00", "A", ASHA, NOW)
        dead = FakePool(db["schema"], fail_always=True)
        outs = [await execute(dead, clinic, pending, NOW) for _ in range(3)]
        return outs, await p.fetchval("SELECT count(*) FROM appointments")

    outs, rows = run(db, fn)
    assert [o.done for o in outs] == [False, False, True] and outs[2].text == GAVE_UP and rows == 0


def test_a_pending_action_expires_and_needs_a_delivered_read_back():
    class Speech:
        def __init__(self, done, interrupted):
            self._d, self.interrupted = done, interrupted

        def done(self):
            return self._d

    p = PendingAction("book", "x", "+919876543210", 1, MON, time(11))
    assert not p.delivered()  # nothing was spoken yet
    p.speech = Speech(True, False)
    assert p.delivered()
    p.speech = Speech(True, True)
    assert not p.delivered()  # the caller cut it off: a "yes" must not count
    assert not p.expired(p.created + 89) and p.expired(p.created + 91)


def test_cancel_and_move_find_the_appointment_by_phone_and_day_without_a_lookup(db):
    """D-042: one tool call, not find_my_appointments then a second model request, then prepare."""

    async def fn(p, clinic):
        await booked(p, clinic)
        cancel = await prepare_cancel(p, clinic, None, ASHA, MON)
        move = await prepare_reschedule(
            p, clinic, None, ASHA, TUE, "10:30", None, NOW, current_day=MON)  # fmt: skip
        return cancel, move

    cancel, move = run(db, fn)
    assert cancel.readback.startswith("cancel the Dental consultation with Dr. Priya Joshi")
    assert move.readback.startswith("move the Dental consultation from Monday 6 January")


def test_finding_by_day_never_touches_someone_elses_appointment_or_guesses(db):
    async def fn(p, clinic):
        await booked(p, clinic)
        await booked(p, clinic, at="12:00")  # the same caller, the same day: two matches
        with pytest.raises(ValueError, match="No booked appointment matches"):
            await prepare_cancel(p, clinic, None, BALA, MON)  # another phone sees nothing
        with pytest.raises(ValueError, match="More than one appointment matches"):
            await prepare_cancel(p, clinic, None, ASHA, MON)  # asks which, never picks
        with pytest.raises(ValueError, match="day of the appointment or its booking code"):
            await prepare_cancel(p, clinic, None, ASHA, None)  # nothing to find it by

    run(db, fn)


def test_when_several_match_the_callers_choice_picks_one_instead_of_looping(db):
    """Call 7b: two appointments the same day, no way to say which, five identical errors."""

    async def fn(p, clinic):
        await booked(p, clinic, who="Joshi", at="11:00")
        await booked(p, clinic, who="Joshi", at="12:00")
        by_time = await prepare_cancel(p, clinic, None, ASHA, MON, "12:00")
        by_doctor = await prepare_cancel(p, clinic, None, ASHA, MON, "11:00 am")
        move = await prepare_reschedule(
            p, clinic, None, ASHA, TUE, "10:30", None, NOW, current_day=MON, which="12:00"
        )
        with pytest.raises(ValueError, match="No booked appointment matches"):
            await prepare_cancel(p, clinic, None, ASHA, MON, "hair")  # no such appointment
        # D-057: the model copies a whole line of the tool's own list back as its choice
        copied = await prepare_cancel(
            p, clinic, None, ASHA, MON, "Dental with Dr. Priya Joshi at 12:00 PM"
        )
        return by_time, by_doctor, move, copied

    by_time, by_doctor, move, copied = run(db, fn)
    assert "at 12:00 PM" in copied.readback
    assert "at 12:00 PM" in by_time.readback and "at 11:00 AM" in by_doctor.readback
    assert "from Monday 6 January at 12:00 PM" in move.readback


def test_a_clash_with_the_same_patient_is_refused_early_not_after_the_read_back(db):
    async def fn(p, clinic):
        await booked(p, clinic, who="Joshi", at="11:00")  # Asha Rao, Monday 11:00
        early = await availability_text(p, clinic, "Skin", MON, None, NOW, "11:00 am", phone=ASHA)
        other = await availability_text(p, clinic, "Skin", MON, None, NOW, "11:00 am", phone=BALA)
        with pytest.raises(ValueError, match="already has a Dental appointment"):
            await prepare_booking(p, clinic, "skin", None, MON, "11:00", "Asha Rao", ASHA, NOW)
        # a family member on the same phone is another patient: no clash; the name is case-blind
        other_person = await patient_clash(p, ASHA, MON, time(11, 0), "Bala Rao")
        same_person = await patient_clash(p, ASHA, MON, time(11, 0), "asha rao")
        return early, other, other_person, same_person

    early, other, other_person, same_person = run(db, fn)
    assert "already has a Dental appointment with Dr. Priya Joshi" in early
    assert "already has" not in other  # another phone: no clash, the normal answer
    assert other_person == "" and "already has" in same_person


def test_a_callback_is_read_back_digit_by_digit_and_needs_a_name():
    from tools.actions import CALLBACK_SAID, prepare_callback

    p = asyncio.run(prepare_callback("98765 43210", "my name is Kavya", "insurance", MON))
    assert p.kind == "callback" and p.topic == "insurance" and p.patient_name == "Kavya"
    assert p.readback == ("a call back from the front desk about insurance, for Kavya, "
                          "phone number 9 8 7 6 5 4 3 2 1 0")  # fmt: skip
    with pytest.raises(ValueError, match="name is needed"):
        asyncio.run(prepare_callback("98765 43210", "  ", "insurance", MON))
    assert "{last4}" in CALLBACK_SAID and "will call you back" in CALLBACK_SAID


def test_a_stored_callback_is_confirmed_only_with_its_row_id(db):
    from tools.actions import prepare_callback

    async def go():
        pool = FakePool(db["schema"])
        try:
            async with pool.acquire() as c:
                clinic = await load_clinic(c)
            p = await prepare_callback("9876500193", "Ravi", "reports", MON)
            out = await execute(pool, clinic, p)
            n = await pool.fetchval(
                "SELECT count(*) FROM callback_requests WHERE phone = '+919876500193'"
            )
            return out, n
        finally:
            await pool.close()

    out, n = asyncio.run(go())
    assert n == 1 and out.done and out.text.startswith("Confirmed: the callback request")
    assert out.say.endswith("number ending 0 1 9 3 during clinic hours.")
