-- 0005 owner profile: details, measurement history, everyday goals, the weekly routine, the
-- weekly training plan and per-date goals. Design: docs/architecture/LOCAL_STORAGE.md 2.5 and
-- 9.1 (M2), with the plan fields of src/api/personal_profile.py and goal_planning.py
-- (routine, training_plan, day_goals) as read on 11 December 2026.
--
-- Queryable plaintext (decision D1): name, date of birth, location, weight and height history,
-- goals, routine (work or free day, wake and bed times), training plan and day goals.
--
-- The owner_profile row is the profile: ProfileStore.get returns None exactly when it is
-- absent. Every other table here hangs off it with ON DELETE CASCADE, so deleting the row
-- (an empty save with no plan) removes goals, plan, day goals and measurement history at once.
-- Count limits (at most 4 everyday goals, at most 4 non-zero goals per date) and the date
-- windows of day goals stay in Python; they are not row constraints.

CREATE TABLE health.owner_profile (
    slot          boolean NOT NULL DEFAULT true CONSTRAINT owner_profile_pkey PRIMARY KEY
                  CONSTRAINT owner_profile_slot_check CHECK (slot),
    date_of_birth date
                  CONSTRAINT owner_profile_date_of_birth_check
                  CHECK (date_of_birth >= DATE '1900-01-01'),
    updated_at    timestamptz NOT NULL DEFAULT now(),
    display_name  text
                  CONSTRAINT owner_profile_display_name_check
                  CHECK (char_length(display_name) BETWEEN 1 AND 160),
    location      text
                  CONSTRAINT owner_profile_location_check CHECK (char_length(location) BETWEEN 1 AND 160)
);

-- History: one row per change. The current weight and height are the newest row of each kind;
-- weight_at and height_at are its recorded_at. A NULL value records that the owner cleared it.
CREATE TABLE health.body_measurement (
    measurement_id bigint GENERATED ALWAYS AS IDENTITY CONSTRAINT body_measurement_pkey PRIMARY KEY,
    recorded_at    timestamptz NOT NULL,
    value          double precision,
    profile_slot   boolean NOT NULL DEFAULT true
                   CONSTRAINT body_measurement_profile_fkey
                   REFERENCES health.owner_profile (slot) ON DELETE CASCADE,
    kind           text NOT NULL
                   CONSTRAINT body_measurement_kind_check CHECK (kind IN ('weight_kg', 'height_cm')),
    CONSTRAINT body_measurement_value_check CHECK (
        value IS NULL
        OR (kind = 'weight_kg' AND value BETWEEN 0.1 AND 1000)
        OR (kind = 'height_cm' AND value BETWEEN 20 AND 300))
);
CREATE INDEX body_measurement_latest
    ON health.body_measurement (kind, recorded_at DESC, measurement_id DESC);

-- Everyday goals (goal_<metric> in the profile). Limits are personal_profile.GOAL_LIMITS.
CREATE TABLE health.daily_goal (
    target       double precision NOT NULL,
    updated_at   timestamptz NOT NULL DEFAULT now(),
    profile_slot boolean NOT NULL DEFAULT true
                 CONSTRAINT daily_goal_profile_fkey
                 REFERENCES health.owner_profile (slot) ON DELETE CASCADE,
    metric       text NOT NULL CONSTRAINT daily_goal_pkey PRIMARY KEY
                 CONSTRAINT daily_goal_metric_check
                 CHECK (metric IN ('steps', 'active_energy_kcal', 'exercise_minutes', 'sleep_hours', 'distance_km',
                                   'basal_energy_kcal')),
    CONSTRAINT daily_goal_target_check CHECK (
        (metric = 'steps' AND target BETWEEN 1 AND 200000)
        OR (metric = 'active_energy_kcal' AND target BETWEEN 1 AND 20000)
        OR (metric = 'exercise_minutes' AND target BETWEEN 1 AND 1440)
        OR (metric = 'sleep_hours' AND target BETWEEN 0.1 AND 24)
        OR (metric = 'distance_km' AND target BETWEEN 0.1 AND 500)
        OR (metric = 'basal_energy_kcal' AND target BETWEEN 1 AND 20000))
);

-- Weekly routine (goal_planning.validate_routine): all seven days or none. Times are whole
-- minutes, returned as HH:MM. `bed` is the bedtime of the evening before that day.
CREATE TABLE health.weekly_routine (
    wake_time    time(0) without time zone
                 CONSTRAINT weekly_routine_wake_time_check CHECK (extract(second FROM wake_time) = 0),
    bed_time     time(0) without time zone
                 CONSTRAINT weekly_routine_bed_time_check CHECK (extract(second FROM bed_time) = 0),
    profile_slot boolean NOT NULL DEFAULT true
                 CONSTRAINT weekly_routine_profile_fkey
                 REFERENCES health.owner_profile (slot) ON DELETE CASCADE,
    weekday      text NOT NULL CONSTRAINT weekly_routine_pkey PRIMARY KEY
                 CONSTRAINT weekly_routine_weekday_check
                 CHECK (weekday IN ('mon', 'tue', 'wed', 'thu', 'fri', 'sat', 'sun')),
    day_type     text NOT NULL
                 CONSTRAINT weekly_routine_day_type_check CHECK (day_type IN ('work', 'free')),
    CONSTRAINT weekly_routine_wake_bed_check
        CHECK (wake_time IS NULL OR bed_time IS NULL OR wake_time <> bed_time)
);

-- Weekly training plan (goal_planning.validate_training_plan): all seven days or none.
CREATE TABLE health.training_plan_day (
    minutes      smallint,
    profile_slot boolean NOT NULL DEFAULT true
                 CONSTRAINT training_plan_day_profile_fkey
                 REFERENCES health.owner_profile (slot) ON DELETE CASCADE,
    weekday      text NOT NULL CONSTRAINT training_plan_day_pkey PRIMARY KEY
                 CONSTRAINT training_plan_day_weekday_check
                 CHECK (weekday IN ('mon', 'tue', 'wed', 'thu', 'fri', 'sat', 'sun')),
    session_type text NOT NULL
                 CONSTRAINT training_plan_day_session_type_check
                 CHECK (session_type IN ('rest', 'run', 'walk', 'cycle', 'swim', 'strength',
                                         'hiit', 'yoga', 'sport', 'other')),
    intensity    text
                 CONSTRAINT training_plan_day_intensity_check
                 CHECK (intensity IN ('easy', 'moderate', 'hard')),
    CONSTRAINT training_plan_day_session_check CHECK (
        (session_type = 'rest' AND minutes IS NULL AND intensity IS NULL)
        OR (session_type <> 'rest' AND minutes IS NOT NULL AND minutes BETWEEN 1 AND 600))
);

-- Goals for one date (goal_planning.validate_day_goal_changes). target 0 means "no goal for
-- this metric on this date" and hides the everyday goal; a missing row means the everyday
-- goal applies. Otherwise the target is within the everyday limits.
CREATE TABLE health.day_goal (
    goal_date    date NOT NULL
                 CONSTRAINT day_goal_date_check CHECK (goal_date >= DATE '1900-01-01'),
    target       double precision NOT NULL,
    profile_slot boolean NOT NULL DEFAULT true
                 CONSTRAINT day_goal_profile_fkey
                 REFERENCES health.owner_profile (slot) ON DELETE CASCADE,
    metric       text NOT NULL
                 CONSTRAINT day_goal_metric_check
                 CHECK (metric IN ('steps', 'active_energy_kcal', 'exercise_minutes', 'sleep_hours', 'distance_km',
                                   'basal_energy_kcal')),
    CONSTRAINT day_goal_pkey PRIMARY KEY (goal_date, metric),
    CONSTRAINT day_goal_target_check CHECK (
        target = 0
        OR (metric = 'steps' AND target BETWEEN 1 AND 200000)
        OR (metric = 'active_energy_kcal' AND target BETWEEN 1 AND 20000)
        OR (metric = 'exercise_minutes' AND target BETWEEN 1 AND 1440)
        OR (metric = 'sleep_hours' AND target BETWEEN 0.1 AND 24)
        OR (metric = 'distance_km' AND target BETWEEN 0.1 AND 500)
        OR (metric = 'basal_energy_kcal' AND target BETWEEN 1 AND 20000))
);

-- A weekly routine or plan is all seven days or none, checked at commit so a store can
-- replace the week row by row inside one transaction.
CREATE FUNCTION health.check_full_week() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    days bigint;
BEGIN
    IF TG_TABLE_NAME = 'weekly_routine' THEN
        SELECT count(*) INTO days FROM health.weekly_routine;
    ELSIF TG_TABLE_NAME = 'training_plan_day' THEN
        SELECT count(*) INTO days FROM health.training_plan_day;
    ELSE
        RAISE EXCEPTION USING ERRCODE = '39P01', MESSAGE = 'check_full_week: unexpected table';
    END IF;
    IF days NOT IN (0, 7) THEN
        RAISE EXCEPTION USING
            ERRCODE = '23514',
            CONSTRAINT = TG_NAME,
            MESSAGE = 'a weekly routine or training plan needs all seven days or none';
    END IF;
    RETURN NULL;
END
$$;

CREATE CONSTRAINT TRIGGER weekly_routine_full_week
    AFTER INSERT OR UPDATE OR DELETE ON health.weekly_routine
    DEFERRABLE INITIALLY DEFERRED
    FOR EACH ROW EXECUTE FUNCTION health.check_full_week();

CREATE CONSTRAINT TRIGGER training_plan_day_full_week
    AFTER INSERT OR UPDATE OR DELETE ON health.training_plan_day
    DEFERRABLE INITIALLY DEFERRED
    FOR EACH ROW EXECUTE FUNCTION health.check_full_week();
