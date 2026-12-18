-- Clinic schema (D-034). Doctors, schedules, exceptions, patients and appointments are DATA.
-- Applied by src/db/migrate.py into a chosen schema (public in prod, a throwaway one in tests).
-- All dates and times here are CLINIC-LOCAL (Asia/Kolkata): a booking is "10:15 on 7 December",
-- so there is no time zone to get wrong between the database and the caller.

CREATE TABLE clinics (
    id            bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    name          text NOT NULL,
    timezone      text NOT NULL DEFAULT 'Asia/Kolkata',
    policy_note   text,                                            -- rules the receptionist states
    window_days   integer NOT NULL DEFAULT 30 CHECK (window_days > 0),  -- how far ahead to book
    min_lead_minutes integer NOT NULL DEFAULT 15 CHECK (min_lead_minutes >= 0)
);

CREATE TABLE doctors (
    id         bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    clinic_id  bigint NOT NULL REFERENCES clinics (id),
    name       text NOT NULL,
    specialty  text NOT NULL,                       -- Dental, Skin, Hair: what a caller books
    qualifications text,
    pronouns   text,
    consultation_fee_inr integer NOT NULL CHECK (consultation_fee_inr >= 0),
    -- What a caller says that this doctor treats. Routing matches the caller's words against
    -- these tags in code, so "dandruff" always means Hair and "rash" always means Skin.
    treated_conditions text[] NOT NULL DEFAULT '{}',
    UNIQUE (clinic_id, name)
);

-- Weekly shifts in clinic time. weekday: 0 = Monday ... 6 = Sunday. A doctor may have several
-- windows a day. A day or time with no row (Sunday, the 14:00-17:00 break) is simply closed.
CREATE TABLE doctor_schedules (
    doctor_id  bigint NOT NULL REFERENCES doctors (id),
    weekday    smallint NOT NULL CHECK (weekday BETWEEN 0 AND 6),
    start_time time NOT NULL,
    end_time   time NOT NULL CHECK (end_time > start_time),
    PRIMARY KEY (doctor_id, weekday, start_time)
);

-- Holidays and leave. doctor_id NULL = the whole clinic. Both times NULL = the whole day.
CREATE TABLE schedule_exceptions (
    id             bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    clinic_id      bigint NOT NULL REFERENCES clinics (id),
    doctor_id      bigint REFERENCES doctors (id),
    exception_date date NOT NULL,
    start_time     time,
    end_time       time,
    reason         text NOT NULL,
    CHECK ((start_time IS NULL) = (end_time IS NULL)),
    CHECK (end_time IS NULL OR end_time > start_time)
);
CREATE INDEX schedule_exceptions_date_idx ON schedule_exceptions (clinic_id, exception_date);

-- A patient is a phone number plus a name (a family may share one phone).
CREATE TABLE patients (
    id         bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    phone      text NOT NULL CHECK (phone ~ '^\+91[6-9][0-9]{9}$'),   -- +91XXXXXXXXXX only
    name       text NOT NULL CHECK (btrim(name) <> ''),
    name_key   text GENERATED ALWAYS AS (lower(btrim(name))) STORED,
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (phone, name_key)
);

CREATE TABLE appointments (
    id               bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    booking_code     text NOT NULL CONSTRAINT appointments_booking_code_key UNIQUE
                     CHECK (booking_code ~ '^MRC-[0-9]{4}$'),         -- spoken: "M R C 4 8 2 1"
    doctor_id        bigint NOT NULL REFERENCES doctors (id),
    patient_id       bigint NOT NULL REFERENCES patients (id),
    appointment_date date NOT NULL,
    slot_start       time NOT NULL,
    slot_end         time NOT NULL,
    status           text NOT NULL DEFAULT 'booked'
                     CHECK (status IN ('booked', 'cancelled', 'rescheduled', 'completed')),
    -- A retry of the same request finds this key and returns the booking instead of a second one.
    idempotency_key  text NOT NULL CONSTRAINT appointments_idempotency_key_key UNIQUE,
    quoted_fee_inr   integer NOT NULL CHECK (quoted_fee_inr >= 0),  -- the fee when it was booked
    rescheduled_from_id bigint REFERENCES appointments (id),        -- the old row this one replaced
    created_at       timestamptz NOT NULL DEFAULT now(),
    -- On the 15-minute grid: :00 :15 :30 :45, no seconds, and exactly 15 minutes long.
    CONSTRAINT appointments_on_grid CHECK (
        extract(minute FROM slot_start) IN (0, 15, 30, 45) AND extract(second FROM slot_start) = 0
    ),
    CONSTRAINT appointments_slot_is_15_minutes CHECK (slot_end = slot_start + INTERVAL '15 minutes')
);
-- THE double-booking guards. Cancelled and rescheduled rows free their slot.
CREATE UNIQUE INDEX uq_appointments_doctor_slot
    ON appointments (doctor_id, appointment_date, slot_start) WHERE status = 'booked';
CREATE UNIQUE INDEX uq_appointments_patient_slot
    ON appointments (patient_id, appointment_date, slot_start) WHERE status = 'booked';
CREATE INDEX appointments_patient_idx ON appointments (patient_id, appointment_date);

-- Hard shift boundaries. A CHECK cannot read another table, so a trigger does: a booked slot
-- must END inside one of the doctor's shifts (blocks 14:00 and 20:00) and not fall in leave.
CREATE FUNCTION appointments_inside_shift() RETURNS trigger AS $$
BEGIN
    IF NEW.status <> 'booked' THEN
        RETURN NEW;
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM doctor_schedules s
        WHERE s.doctor_id = NEW.doctor_id
          AND s.weekday = EXTRACT(ISODOW FROM NEW.appointment_date)::int - 1
          AND NEW.slot_start >= s.start_time
          AND NEW.slot_start + INTERVAL '15 minutes' <= s.end_time
    ) THEN
        RAISE EXCEPTION 'slot_outside_shift' USING ERRCODE = 'check_violation';
    END IF;
    IF EXISTS (
        SELECT 1 FROM schedule_exceptions e JOIN doctors d ON d.id = NEW.doctor_id
        WHERE e.clinic_id = d.clinic_id AND e.exception_date = NEW.appointment_date
          AND (e.doctor_id IS NULL OR e.doctor_id = NEW.doctor_id)
          AND (e.start_time IS NULL
               OR (NEW.slot_start >= e.start_time AND NEW.slot_start < e.end_time))
    ) THEN
        RAISE EXCEPTION 'doctor_or_clinic_unavailable' USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

CREATE TRIGGER appointments_inside_shift_trg
    BEFORE INSERT OR UPDATE OF doctor_id, appointment_date, slot_start, status ON appointments
    FOR EACH ROW EXECUTE FUNCTION appointments_inside_shift();

-- D-081: a caller who needs a person (insurance, reports, a medical question) leaves a callback
-- request for the front desk. A topic category only: the caller's own words are never stored
-- (DPDP Act: a health question is sensitive data). One open request per phone, topic and day.
CREATE TABLE callback_requests (
    id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    clinic_id       bigint NOT NULL REFERENCES clinics (id),
    phone           text NOT NULL CHECK (phone ~ '^\+91[6-9][0-9]{9}$'),
    caller_name     text NOT NULL CHECK (btrim(caller_name) <> ''),
    topic           text NOT NULL
                    CHECK (topic IN ('insurance', 'reports', 'billing', 'medical question', 'other')),
    status          text NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'done')),
    idempotency_key text NOT NULL CONSTRAINT callback_requests_idempotency_key_key UNIQUE,
    created_at      timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX callback_requests_open_idx ON callback_requests (clinic_id, created_at)
    WHERE status = 'open';
