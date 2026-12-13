-- 0011 planning: the nutrition profile and its meal times, the owner's clinician bounds, AI
-- target proposals, the append-only target history, meal plans with per-item nutrient
-- snapshots, calendar entry states, the insert-only NUT-RA-1b acceptance, and an optional
-- start time on the training plan. Design: docs/architecture/NUTRITION_AND_CALENDAR.md 3, 6.3,
-- 8.1 and 12.2 (NUT-03), ADR-019 and ADR-015, with the review findings N-1, N-2, RA-1, L7 and
-- L8 (HEALTH_PAGE_AND_CHAT.md 15). Number assigned by the lead at build (L8). Forward-only and
-- additive: no earlier file is amended and no existing row changes. Rollback is a later forward
-- migration, run only with the owner's agreement and after a backup, that drops the ten tables
-- and the training_plan_day.start_time column (11).
--
-- The SQLite twin is api.planning_store (NUT-04); its validators run before every write here,
-- and every CHECK below mirrors one of its closed sets or limits (9.1 M2). Bounds, the energy
-- floor, solver residuals, the N-2 filters and the clinician confirmation rules are applied by
-- nutrition_plan (NUT-06) and the routes (NUT-08); the database only records.
--
-- Application-encrypted (key check: nonce (12) || AES-256-GCM || tag (16), key purpose
-- `pg planning v1` from config.derive_key; the store seals and opens them). The plaintext is the
-- compact JSON encoding of the value (ensure_ascii off). The associated data is
-- 'pg planning ' || <table>.<column> || ' v1' || 0x00 || <row key>, so a ciphertext copied to
-- another row, column or revision does not open:
--   nutrition_profile.meal_schedule_labels_enc  {slot key: owner label}; row key '1:' ||
--                               revision. NULL when no slot has a label. At most 2 KiB + 28.
--   safety_bound.source_label_enc   owner text, 120 characters; row key nutrient || ':' ||
--                               revision. At most 482 + 28 bytes.
--   safety_bound.note_enc       owner text, 1,000 characters; same row key. At most 4,002 + 28.
--   target_proposal.content_enc {values, citations} as the AI model wrote them (each at most
--                               32 KiB of JSON); row key the proposal id as 32 hex. Sealed,
--                               not plaintext as section 3 drew it, because the model's reasons
--                               sentences restate the owner's shared figures.
--   target_set.note_enc         owner text, 1,000 characters; row key the version.
--   meal_plan_meal.label_enc    owner text, 40 characters; row key plan id (32 hex) || ':' ||
--                               version || ':' || day (ISO) || ':' || slot. At most 162 + 28.
-- No owner-typed text is a column anywhere in this file.
--
-- Queryable plaintext, kept in the clear because the store's queries and checks need it:
--   closed sets      allergens, intolerances, pattern, clinician_flag, sex_for_reference, goal,
--                    calendar_privacy, meal slot keys and day types, bound nutrient and source,
--                    proposal and plan states, rejection and review codes, origin, created_by,
--                    timing_basis, calendar kind, the NUT-RA text version
--   numbers          bound low and high, target values, grams, the per-item nutrient snapshot
--                    (amount and known | missing | below_reporting_limit), gaps, revisions,
--                    versions, calendar sequence
--   dates and times  meal times, plan weeks and meal days, created, accepted, entered and
--                    stamped times, calendar cancel dates, the risk acceptance time
--   tokens           food references and food names from the public food library, excluded food
--                    references and food group names, model and prompt identifiers, share log
--                    ids, the food build name, the solver residuals (numbers from NUT-06), the
--                    calendar uid (an HMAC) and state SHA-256, the SHA-256 of the public NUT-RA
--                    text
--
-- Residual risk (L7, NT16, accepted in NUTRITION_AND_CALENDAR.md 3): anyone who can read this
-- database (a pg_dump, a backup file opened with its key, or a session with phi_app rights) can
-- infer health facts from the closed sets in the clear, for example a listed allergen or
-- intolerance, an eating pattern, a goal or that a clinician flag is set, and from the food
-- names and amounts of saved plans, and can read the routine from meal times, plan weeks,
-- acceptance times and the calendar kinds. This is the same exposure ADR-015 D1 accepts for
-- test names. The food library names and excluded group names are accepted as plain text on the
-- condition that the routes take them from the library and never from free owner input; the
-- store accepts any plain text there, so a route that lets the owner type them would need a new
-- migration that seals them.
--
-- Array checks: each element matches, and joining with the separator and splitting again gives
-- back as many elements, so an element holding the separator cannot pass as two.
--
-- Limits that depend on other rows (a meal day inside its plan's week, distinct slots and times
-- per day type, distinct closed-set entries, a cited proposal still open, one accepted plan per
-- lineage) are checked by the store; a CHECK cannot read other rows. One accepted plan per week
-- is an index.

-- The nutrition profile (3): one row. Meal times are rows of nutrition_meal_slot.
CREATE TABLE health.nutrition_profile (
    singleton                boolean NOT NULL DEFAULT true
                             CONSTRAINT nutrition_profile_pkey PRIMARY KEY
                             CONSTRAINT nutrition_profile_singleton_check CHECK (singleton),
    revision                 integer NOT NULL
                             CONSTRAINT nutrition_profile_revision_check CHECK (revision >= 1),
    updated_at               timestamptz NOT NULL,
    training_gap_before_min  smallint
                             CONSTRAINT nutrition_profile_gap_before_check
                             CHECK (training_gap_before_min BETWEEN 0 AND 240),
    training_gap_after_min   smallint
                             CONSTRAINT nutrition_profile_gap_after_check
                             CHECK (training_gap_after_min BETWEEN 0 AND 240),
    allergens                text[] NOT NULL
                             CONSTRAINT nutrition_profile_allergens_check CHECK (
                                 coalesce(array_ndims(allergens), 1) = 1
                                 AND allergens <@ ARRAY['peanut', 'tree_nuts', 'milk', 'egg',
                                     'sesame', 'fish', 'crustacea', 'molluscs', 'soy', 'wheat',
                                     'gluten_cereals', 'lupin', 'sulphites']::text[]),
    intolerances             text[] NOT NULL
                             CONSTRAINT nutrition_profile_intolerances_check CHECK (
                                 coalesce(array_ndims(intolerances), 1) = 1
                                 AND intolerances <@ ARRAY['lactose', 'gluten']::text[]),
    pattern                  text NOT NULL
                             CONSTRAINT nutrition_profile_pattern_check
                             CHECK (pattern IN ('omnivore', 'pescatarian', 'vegetarian', 'vegan')),
    -- '<source>:<version>:<id>' food library references, at most 500.
    excluded_food_refs       text[] NOT NULL
                             CONSTRAINT nutrition_profile_food_refs_check CHECK (
                                 CASE
                                     WHEN cardinality(excluded_food_refs) = 0 THEN true
                                     WHEN array_ndims(excluded_food_refs) <> 1
                                          OR cardinality(excluded_food_refs) > 500 THEN false
                                     ELSE array_position(excluded_food_refs, NULL) IS NULL
                                          AND coalesce(array_length(string_to_array(
                                                  array_to_string(excluded_food_refs, ' '), ' '), 1) = cardinality(excluded_food_refs), false)
                                          AND array_to_string(excluded_food_refs, ' ')
                                              ~ ('^[A-Za-z0-9_.-]{1,40}:[A-Za-z0-9_.-]{1,40}:[A-Za-z0-9_.-]{1,40}'
                                                 '( [A-Za-z0-9_.-]{1,40}:[A-Za-z0-9_.-]{1,40}:[A-Za-z0-9_.-]{1,40})*$')
                                 END),
    -- Food library group names, at most 100 of 1 to 120 characters without control characters.
    excluded_groups          text[] NOT NULL
                             CONSTRAINT nutrition_profile_groups_check CHECK (
                                 CASE
                                     WHEN cardinality(excluded_groups) = 0 THEN true
                                     WHEN array_ndims(excluded_groups) <> 1
                                          OR cardinality(excluded_groups) > 100 THEN false
                                     ELSE array_position(excluded_groups, NULL) IS NULL
                                          AND coalesce(array_length(string_to_array(
                                                  array_to_string(excluded_groups, chr(31)), chr(31)), 1) = cardinality(excluded_groups), false)
                                          AND array_to_string(excluded_groups, chr(31))
                                              ~ ('^[^\u0001-\u001f\u007f-\u009f]{1,120}'
                                                 '(\u001f[^\u0001-\u001f\u007f-\u009f]{1,120})*$')
                                 END),
    meal_schedule_labels_enc bytea
                             CONSTRAINT nutrition_profile_labels_check
                             CHECK (octet_length(meal_schedule_labels_enc) BETWEEN 29 AND 2076), -- 2 KiB + 28
    clinician_flag           text NOT NULL
                             CONSTRAINT nutrition_profile_clinician_flag_check
                             CHECK (clinician_flag IN ('no', 'yes', 'not_said')),
    sex_for_reference        text NOT NULL
                             CONSTRAINT nutrition_profile_sex_check
                             CHECK (sex_for_reference IN ('female', 'male', 'not_said')),
    goal                     text NOT NULL
                             CONSTRAINT nutrition_profile_goal_check
                             CHECK (goal IN ('maintain', 'lose', 'gain', 'performance', 'not_set')),
    calendar_privacy         text NOT NULL
                             CONSTRAINT nutrition_profile_calendar_privacy_check
                             CHECK (calendar_privacy IN ('minimal', 'standard', 'detailed'))
);

-- The profile's meal times per day type (3 `meal_schedule`): a closed slot key at a whole
-- minute, each slot and each time once per day type. Typed rows rather than the jsonb section 3
-- drew, so every rule is a constraint. They go with the profile.
CREATE TABLE health.nutrition_meal_slot (
    profile_slot boolean NOT NULL DEFAULT true
                 CONSTRAINT nutrition_meal_slot_profile_fkey
                 REFERENCES health.nutrition_profile ON DELETE CASCADE,
    start_local  time(0) NOT NULL
                 CONSTRAINT nutrition_meal_slot_start_check
                 CHECK (extract(second FROM start_local) = 0),
    day_type     text NOT NULL
                 CONSTRAINT nutrition_meal_slot_day_type_check CHECK (day_type IN ('work', 'free')),
    slot         text NOT NULL
                 CONSTRAINT nutrition_meal_slot_slot_check
                 CHECK (slot IN ('breakfast', 'snack_1', 'lunch', 'snack_2', 'dinner', 'snack_3')),
    CONSTRAINT nutrition_meal_slot_pkey PRIMARY KEY (day_type, slot),
    CONSTRAINT nutrition_meal_slot_time_key UNIQUE (day_type, start_local)
);

-- The owner's clinician bounds (4.1, N-1), one per nutrient, stored with their source.
-- `reference` bounds ship with the code; the check allows the value so a later import can.
CREATE TABLE health.safety_bound (
    nutrient         text NOT NULL CONSTRAINT safety_bound_pkey PRIMARY KEY
                     CONSTRAINT safety_bound_nutrient_check
                     CHECK (nutrient IN ('energy_kcal', 'protein_pct', 'fat_pct', 'carb_pct',
                                         'protein_g', 'fibre_g')),
    revision         integer NOT NULL CONSTRAINT safety_bound_revision_check CHECK (revision >= 1),
    entered_at       timestamptz NOT NULL,
    low              numeric,
    high             numeric,
    source           text NOT NULL
                     CONSTRAINT safety_bound_source_check CHECK (source IN ('clinician', 'reference')),
    source_label_enc bytea
                     CONSTRAINT safety_bound_source_label_check
                     CHECK (octet_length(source_label_enc) BETWEEN 29 AND 510),
    note_enc         bytea
                     CONSTRAINT safety_bound_note_check
                     CHECK (octet_length(note_enc) BETWEEN 29 AND 4030),
    -- At least one limit, low not above high, each from 0 to the nutrient's limit
    -- (planning_store.BOUND_RANGES). NaN sorts above every number, so it is refused too.
    CONSTRAINT safety_bound_value_check CHECK (
        (low IS NOT NULL OR high IS NOT NULL)
        AND (low IS NULL OR high IS NULL OR low <= high)
        AND coalesce(low, 0) >= 0
        AND coalesce(high, 0) >= 0
        AND coalesce(greatest(low, high), 0) <= CASE nutrient
            WHEN 'energy_kcal' THEN 20000
            WHEN 'protein_g' THEN 1000
            WHEN 'fibre_g' THEN 300
            ELSE 100 END)
);

-- AI target proposals (4.3, N2). `expired` is computed on read (7 days) and never stored by the
-- store; the check allows it as section 3 lists it. Invalid proposals keep their codes.
CREATE TABLE health.target_proposal (
    proposal_id     uuid NOT NULL CONSTRAINT target_proposal_pkey PRIMARY KEY,
    created_at      timestamptz NOT NULL,
    model           text
                    CONSTRAINT target_proposal_model_check
                    CHECK (model ~ '^[A-Za-z0-9][A-Za-z0-9_.:/-]{0,119}$'),
    prompt_version  text
                    CONSTRAINT target_proposal_prompt_version_check
                    CHECK (prompt_version ~ '^[A-Za-z0-9][A-Za-z0-9_.:/-]{0,119}$'),
    share_id        text
                    CONSTRAINT target_proposal_share_id_check
                    CHECK (share_id ~ '^[A-Za-z0-9_-]{1,64}$'),
    content_enc     bytea NOT NULL
                    CONSTRAINT target_proposal_content_check
                    CHECK (octet_length(content_enc) BETWEEN 29 AND 65628),          -- 64 KiB + 92
    state           text NOT NULL
                    CONSTRAINT target_proposal_state_check
                    CHECK (state IN ('proposed', 'accepted', 'rejected', 'invalid', 'expired')),
    rejection_codes text[] NOT NULL
                    CONSTRAINT target_proposal_rejection_codes_check CHECK (
                        CASE
                            WHEN cardinality(rejection_codes) = 0 THEN true
                            WHEN array_ndims(rejection_codes) <> 1
                                 OR cardinality(rejection_codes) > 40 THEN false
                            ELSE array_position(rejection_codes, NULL) IS NULL
                                 AND coalesce(array_length(string_to_array(
                                         array_to_string(rejection_codes, ','), ','), 1) = cardinality(rejection_codes), false)
                                 AND array_to_string(rejection_codes, ',')
                                     ~ '^[a-z][a-z0-9_]{0,39}(,[a-z][a-z0-9_]{0,39})*$'
                        END),
    CONSTRAINT target_proposal_state_codes_check
        CHECK ((state = 'invalid') = (cardinality(rejection_codes) > 0))
);

-- Accepted targets (3): append-only history, the newest version is current. phi_app may SELECT
-- and INSERT only. A proposal cited by a version stays (no cascade).
CREATE TABLE health.target_set (
    version             integer NOT NULL CONSTRAINT target_set_pkey PRIMARY KEY
                        CONSTRAINT target_set_version_check CHECK (version >= 1),
    accepted_at         timestamptz NOT NULL,
    proposal_id         uuid
                        CONSTRAINT target_set_proposal_id_fkey REFERENCES health.target_proposal,
    energy_kcal         numeric,
    protein_g           numeric,
    carb_g              numeric,
    fat_g               numeric,
    fibre_g             numeric,
    clinician_confirmed boolean NOT NULL,
    origin              text NOT NULL
                        CONSTRAINT target_set_origin_check CHECK (origin IN ('owner', 'proposal')),
    -- Accepted "foods to limit": closed codes, at most 20.
    limits              text[] NOT NULL
                        CONSTRAINT target_set_limits_check CHECK (
                            CASE
                                WHEN cardinality(limits) = 0 THEN true
                                WHEN array_ndims(limits) <> 1 OR cardinality(limits) > 20 THEN false
                                ELSE array_position(limits, NULL) IS NULL
                                     AND coalesce(array_length(string_to_array(
                                             array_to_string(limits, ','), ','), 1) = cardinality(limits), false)
                                     AND array_to_string(limits, ',')
                                         ~ '^[a-z][a-z0-9_]{0,39}(,[a-z][a-z0-9_]{0,39})*$'
                            END),
    note_enc            bytea
                        CONSTRAINT target_set_note_check CHECK (octet_length(note_enc) BETWEEN 29 AND 4030),
    CONSTRAINT target_set_origin_proposal_check CHECK (origin <> 'proposal' OR proposal_id IS NOT NULL),
    CONSTRAINT target_set_present_check
        CHECK (num_nonnulls(energy_kcal, protein_g, carb_g, fat_g, fibre_g) > 0),
    -- planning_store.TARGET_RANGES; NaN is refused.
    CONSTRAINT target_set_values_check CHECK (
        coalesce(energy_kcal BETWEEN 1 AND 20000, true)
        AND coalesce(protein_g BETWEEN 0 AND 2000, true)
        AND coalesce(carb_g BETWEEN 0 AND 2000, true)
        AND coalesce(fat_g BETWEEN 0 AND 2000, true)
        AND coalesce(fibre_g BETWEEN 0 AND 300, true))
);
REVOKE UPDATE, DELETE ON TABLE health.target_set FROM phi_app;

-- Meal plan versions (3, 5.4). A lineage is plan_id; a revision is a new version. `needs_review`
-- (N-2) carries its closed codes and is never accepted before an edit; a superseded version
-- keeps the codes it had. accepted_at and clinician_confirmed are set together on acceptance.
CREATE TABLE health.meal_plan (
    plan_id             uuid NOT NULL,
    version             integer NOT NULL CONSTRAINT meal_plan_version_check CHECK (version >= 1),
    week_start          date NOT NULL
                        CONSTRAINT meal_plan_week_start_check
                        CHECK (week_start >= DATE '2000-01-01' AND extract(isodow FROM week_start) = 1),
    target_version      integer CONSTRAINT meal_plan_target_version_check CHECK (target_version >= 1),
    created_at          timestamptz NOT NULL,
    accepted_at         timestamptz,
    clinician_confirmed boolean,
    state               text NOT NULL
                        CONSTRAINT meal_plan_state_check
                        CHECK (state IN ('draft', 'accepted', 'needs_review', 'superseded')),
    review_codes        text[] NOT NULL
                        CONSTRAINT meal_plan_review_codes_check CHECK (
                            coalesce(array_ndims(review_codes), 1) = 1
                            AND review_codes <@ ARRAY['allergen', 'allergen_uncertain', 'intolerance',
                                'pattern', 'excluded_food', 'excluded_group', 'supplement',
                                'unknown_food']::text[]),
    created_by          text NOT NULL
                        CONSTRAINT meal_plan_created_by_check CHECK (created_by IN ('owner', 'ai')),
    food_build          text
                        CONSTRAINT meal_plan_food_build_check
                        CHECK (food_build ~ '^[A-Za-z0-9][A-Za-z0-9_.:/-]{0,119}$'),
    model               text
                        CONSTRAINT meal_plan_model_check
                        CHECK (model ~ '^[A-Za-z0-9][A-Za-z0-9_.:/-]{0,119}$'),
    prompt_version      text
                        CONSTRAINT meal_plan_prompt_version_check
                        CHECK (prompt_version ~ '^[A-Za-z0-9][A-Za-z0-9_.:/-]{0,119}$'),
    share_id            text
                        CONSTRAINT meal_plan_share_id_check CHECK (share_id ~ '^[A-Za-z0-9_-]{1,64}$'),
    -- The solver's residuals as NUT-06 returned them: json (not jsonb) keeps the key order the
    -- SQLite store returns. At most 32 KiB of compact JSON (planning_store.MAX_JSON_BYTES).
    solver              json
                        CONSTRAINT meal_plan_solver_check
                        CHECK (json_typeof(solver) = 'object' AND octet_length(solver::text) <= 32768),
    CONSTRAINT meal_plan_pkey PRIMARY KEY (plan_id, version),
    CONSTRAINT meal_plan_acceptance_check CHECK (
        (accepted_at IS NULL) = (clinician_confirmed IS NULL)
        AND (state <> 'accepted' OR accepted_at IS NOT NULL)
        AND (state <> 'draft' OR accepted_at IS NULL)),
    CONSTRAINT meal_plan_review_state_check CHECK (
        (state <> 'needs_review' OR cardinality(review_codes) > 0)
        AND (state IN ('needs_review', 'superseded') OR cardinality(review_codes) = 0))
);
-- One accepted plan per week (3).
CREATE UNIQUE INDEX meal_plan_one_accepted_week ON health.meal_plan (week_start)
    WHERE state = 'accepted';

-- The meals of one plan version: one per day and closed slot key, at a whole minute.
CREATE TABLE health.meal_plan_meal (
    plan_id      uuid NOT NULL,
    version      integer NOT NULL,
    day          date NOT NULL CONSTRAINT meal_plan_meal_day_check CHECK (day >= DATE '2000-01-01'),
    start_local  time(0) NOT NULL
                 CONSTRAINT meal_plan_meal_start_check CHECK (extract(second FROM start_local) = 0),
    slot         text NOT NULL
                 CONSTRAINT meal_plan_meal_slot_check
                 CHECK (slot IN ('breakfast', 'snack_1', 'lunch', 'snack_2', 'dinner', 'snack_3')),
    timing_basis text NOT NULL
                 CONSTRAINT meal_plan_meal_timing_basis_check
                 CHECK (timing_basis IN ('schedule', 'moved_for_training', 'owner')),
    label_enc    bytea
                 CONSTRAINT meal_plan_meal_label_check CHECK (octet_length(label_enc) BETWEEN 29 AND 190),
    CONSTRAINT meal_plan_meal_pkey PRIMARY KEY (plan_id, version, day, slot),
    CONSTRAINT meal_plan_meal_plan_fkey FOREIGN KEY (plan_id, version)
        REFERENCES health.meal_plan ON DELETE CASCADE
);

-- The foods of one meal, in order, each with its nutrient snapshot (2.1, NT12): every
-- planning_store.ITEM_NUTRIENTS key, each {amount, state} with a decimal text when known, null
-- when missing, and exactly '0' when below the source's reporting limit.
CREATE TABLE health.meal_plan_item (
    plan_id   uuid NOT NULL,
    version   integer NOT NULL,
    day       date NOT NULL,
    grams     numeric(4, 1) NOT NULL CONSTRAINT meal_plan_item_grams_check CHECK (grams BETWEEN 5 AND 600),
    position  smallint NOT NULL CONSTRAINT meal_plan_item_position_check CHECK (position BETWEEN 0 AND 11),
    slot      text NOT NULL,
    food_ref  text NOT NULL
              CONSTRAINT meal_plan_item_food_ref_check
              CHECK (food_ref ~ '^[A-Za-z0-9_.-]{1,40}:[A-Za-z0-9_.-]{1,40}:[A-Za-z0-9_.-]{1,40}$'),
    food_name text NOT NULL
              CONSTRAINT meal_plan_item_food_name_check
              CHECK (char_length(food_name) BETWEEN 1 AND 200
                     AND food_name !~ '[\u0001-\u001f\u007f-\u009f]'),
    nutrients jsonb NOT NULL
              CONSTRAINT meal_plan_item_nutrients_check CHECK (
                  jsonb_typeof(nutrients) = 'object'
                  AND nutrients ?& ARRAY['energy_kj', 'energy_kcal', 'protein_g', 'fat_g',
                      'saturated_fat_g', 'carb_g', 'sugars_g', 'fibre_g', 'sodium_mg']
                  AND NOT jsonb_path_exists(nutrients,
                      '$.keyvalue() ? (!(@.key like_regex "^(energy_kj|energy_kcal|protein_g|fat_g|saturated_fat_g|carb_g|sugars_g|fibre_g|sodium_mg)$"))')
                  AND NOT jsonb_path_exists(nutrients,
                      '$.* ? (@.type() != "object"
                              || exists(@.keyvalue() ? (@.key != "amount" && @.key != "state"))
                              || @.state.type() != "string"
                              || !((@.state == "known" && @.amount.type() == "string"
                                    && @.amount like_regex "^(0|[1-9][0-9]{0,6})([.][0-9]{1,4})?$")
                                   || (@.state == "missing" && @.amount.type() == "null")
                                   || (@.state == "below_reporting_limit" && @.amount.type() == "string"
                                       && @.amount == "0")))')),
    CONSTRAINT meal_plan_item_pkey PRIMARY KEY (plan_id, version, day, slot, position),
    CONSTRAINT meal_plan_item_meal_fkey FOREIGN KEY (plan_id, version, day, slot)
        REFERENCES health.meal_plan_meal ON DELETE CASCADE
);

-- Calendar entry states for the feed (6.3, 6.4): a changed rendering adds 1 to the sequence
-- and stamps DTSTAMP. Byte order ("C") as SQLite compares the uids.
CREATE TABLE health.calendar_entry (
    uid          text COLLATE "C" NOT NULL CONSTRAINT calendar_entry_pkey PRIMARY KEY
                 CONSTRAINT calendar_entry_uid_check CHECK (uid ~ '^[A-Za-z0-9][A-Za-z0-9._@-]{0,199}$'),
    sequence     integer NOT NULL CONSTRAINT calendar_entry_sequence_check CHECK (sequence >= 0),
    stamped_at   timestamptz NOT NULL,
    cancel_until date
                 CONSTRAINT calendar_entry_cancel_until_check CHECK (cancel_until >= DATE '2000-01-01'),
    kind         text NOT NULL
                 CONSTRAINT calendar_entry_kind_check
                 CHECK (kind IN ('test', 'appointment', 'meal', 'training', 'workout')),
    state_sha256 text NOT NULL
                 CONSTRAINT calendar_entry_state_check CHECK (state_sha256 ~ '^[0-9a-f]{64}$')
);

-- The owner's in-app acceptance of a NUT-RA text version (8.1, RA-1): insert-only. Only the
-- version label and the SHA-256 of the public text are stored, never owner data.
CREATE TABLE health.risk_acceptance (
    acceptance_id bigint GENERATED ALWAYS AS IDENTITY CONSTRAINT risk_acceptance_pkey PRIMARY KEY,
    accepted_at   timestamptz NOT NULL,
    text_version  text NOT NULL
                  CONSTRAINT risk_acceptance_text_version_check
                  CHECK (text_version ~ '^NUT-RA-[0-9A-Za-z]{1,8}$'),
    text_sha256   text NOT NULL
                  CONSTRAINT risk_acceptance_text_sha256_check CHECK (text_sha256 ~ '^[0-9a-f]{64}$')
);
REVOKE UPDATE, DELETE ON TABLE health.risk_acceptance FROM phi_app;

-- An optional session start time (3, NUT-07): a whole minute, never on a rest day. Existing rows
-- read NULL ("no time"); nothing is backfilled.
ALTER TABLE health.training_plan_day
    ADD COLUMN start_time time(0)
        CONSTRAINT training_plan_day_start_time_check CHECK (extract(second FROM start_time) = 0),
    ADD CONSTRAINT training_plan_day_start_rest_check
        CHECK (session_type <> 'rest' OR start_time IS NULL);
