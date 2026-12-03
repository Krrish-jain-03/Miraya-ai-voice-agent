-- Phase 2 clinic schema. Clinics, practitioners, services and hours are DATA, not code.
-- Applied by src/db/migrate.py into a chosen schema (public in prod, a throwaway one in tests).

-- Teaches GiST how to compare plain "=" on ids, so one EXCLUDE can mix "=" and range "&&".
CREATE EXTENSION IF NOT EXISTS btree_gist;

CREATE TABLE clinics (
    id       bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    name     text NOT NULL,
    timezone text NOT NULL DEFAULT 'Asia/Kolkata',
    -- Appointment start times fall on this grid inside a doctor's window (15 = :00 :15 :30 :45).
    slot_step_minutes integer NOT NULL DEFAULT 15 CHECK (slot_step_minutes > 0),
    -- Clinic rules the receptionist must state (e.g. procedures are not bookable by phone).
    policy_note text
);

CREATE TABLE practitioners (
    id        bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    clinic_id bigint NOT NULL REFERENCES clinics (id),
    name      text NOT NULL,
    specialty text NOT NULL,
    qualifications text,
    pronouns  text
);

CREATE TABLE services (
    id               bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    clinic_id        bigint NOT NULL REFERENCES clinics (id),
    name             text NOT NULL,
    duration_minutes integer NOT NULL CHECK (duration_minutes > 0),
    fee_inr          integer CHECK (fee_inr >= 0),  -- flat fee per visit; NULL = not published
    conditions       text[] NOT NULL DEFAULT '{}',  -- what callers say that this service treats
    UNIQUE (clinic_id, name)
);

-- Which practitioner performs which service.
CREATE TABLE practitioner_services (
    practitioner_id bigint NOT NULL REFERENCES practitioners (id),
    service_id      bigint NOT NULL REFERENCES services (id),
    PRIMARY KEY (practitioner_id, service_id)
);

-- Weekly schedule in the clinic's local time. weekday: 0 = Monday ... 6 = Sunday. A doctor may
-- have several windows a day; a day or time with no row (Sunday, the mid-day break) is closed.
CREATE TABLE doctor_schedules (
    practitioner_id bigint NOT NULL REFERENCES practitioners (id),
    weekday         smallint NOT NULL CHECK (weekday BETWEEN 0 AND 6),
    start_time      time NOT NULL,
    end_time        time NOT NULL CHECK (end_time > start_time),
    PRIMARY KEY (practitioner_id, weekday, start_time)
);

CREATE TABLE appointments (
    id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    practitioner_id bigint NOT NULL,
    service_id      bigint NOT NULL,
    patient_name    text NOT NULL,
    patient_phone   text NOT NULL CHECK (patient_phone ~ '^\+[1-9][0-9]{7,14}$'), -- E.164
    start_time      timestamptz NOT NULL,
    end_time        timestamptz NOT NULL CHECK (end_time > start_time),
    status          text NOT NULL DEFAULT 'booked'
                    CHECK (status IN ('booked', 'cancelled', 'completed')),
    created_at      timestamptz NOT NULL DEFAULT now(),
    -- A practitioner can only perform services they are linked to.
    FOREIGN KEY (practitioner_id, service_id)
        REFERENCES practitioner_services (practitioner_id, service_id),
    -- THE double-booking guard: no two active appointments for one practitioner may overlap.
    -- tstzrange is [start, end), so back-to-back slots are allowed. Cancelled rows free the slot.
    EXCLUDE USING gist (
        practitioner_id WITH =,
        tstzrange(start_time, end_time) WITH &&
    ) WHERE (status = 'booked')
);

-- One row per mutating request; the PRIMARY KEY makes a retry hit a conflict, not a duplicate.
CREATE TABLE idempotency_keys (
    key            text PRIMARY KEY,
    action         text NOT NULL CHECK (action IN ('book', 'cancel', 'reschedule')),
    appointment_id bigint NOT NULL REFERENCES appointments (id),
    created_at     timestamptz NOT NULL DEFAULT now()
);
