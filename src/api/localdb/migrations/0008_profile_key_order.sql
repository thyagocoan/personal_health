-- 0008 the key order of the owner profile payload (STORAGE-10b). Design: LOCAL_STORAGE.md 2.5
-- and 4.2; the PostgreSQL ProfileStore answers the goal-planning and profile routes byte for byte
-- as the SQLite store does, whose JSON keeps the order in which its keys were first written.
-- Forward-only and additive: existing rows keep their values and read in the save order, as
-- before this file. Rollback is a later forward migration that drops both columns.
--
--   owner_profile.plan_last  true when a plan change (routine, training plan or day goals)
--                            created the profile and the profile form has not saved it since.
--                            The SQLite store then lists the details in alphabetical order,
--                            weight_at and height_at, and the plan fields last.
--   day_goal.metric_order    where the metric sits within its date, in the order the owner first
--                            set it (goal_planning.merge_day_goals keeps insertion order). One
--                            date holds at most one row per GOAL_LIMITS metric, so 0 to 5. NULL
--                            (rows written before 0008) reads after them, in GOAL_LIMITS order.

ALTER TABLE health.owner_profile
    ADD COLUMN IF NOT EXISTS plan_last boolean NOT NULL DEFAULT false;

ALTER TABLE health.day_goal
    ADD COLUMN IF NOT EXISTS metric_order smallint
        CONSTRAINT day_goal_metric_order_check CHECK (metric_order BETWEEN 0 AND 5);
