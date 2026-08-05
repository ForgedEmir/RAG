-- ============================================================================
-- Migration: de-duplicate conversations.session_id before adding a UNIQUE
-- constraint (Bug #8 fix).
--
-- WHY THIS EXISTS:
-- _get_or_create_conversation() used to do a check-then-insert with no DB
-- constraint backing it. Two concurrent /api/ask calls on the same
-- session_id could both insert a row, producing duplicate conversation
-- rows with messages split/interleaved between them.
--
-- Adding `UNIQUE (session_id)` directly (as now declared in
-- supabase_schema.sql) will FAIL if any duplicate session_id already
-- exists from this race having already happened in production. This
-- script fixes that safely: it reassigns any messages pointing at a
-- duplicate conversation row to the row being kept BEFORE deleting the
-- duplicate, so no messages are lost (messages.conversation_id has
-- ON DELETE CASCADE - deleting a duplicate without reassigning first
-- would silently delete its messages too).
--
-- HOW TO USE:
-- 1. Read this whole file before running it.
-- 2. Back up your database (or at least the `conversations` and
--    `messages` tables) first.
-- 3. Run the two SELECT-only preview queries below and check the output
--    makes sense for your data before running the writes.
-- 4. Run the whole script (it's wrapped in a transaction - if anything
--    fails, nothing is committed).
-- 5. Safe to run more than once: if there are no duplicates left and the
--    constraint/function already exist, this is a no-op.
-- ============================================================================


-- ---- PREVIEW (read-only, run this first) ----------------------------------

-- How many session_ids have duplicate conversation rows, and how many
-- extra rows would be removed.
SELECT
    COUNT(*) FILTER (WHERE rn > 1)                    AS duplicate_rows_to_remove,
    COUNT(DISTINCT session_id) FILTER (WHERE rn > 1)   AS distinct_sessions_affected
FROM (
    SELECT session_id, id,
           ROW_NUMBER() OVER (PARTITION BY session_id ORDER BY created_at ASC, id ASC) AS rn
    FROM conversations
) ranked;

-- How many messages currently point at a row that would be deleted (i.e.
-- how many messages this script will reassign, not delete).
SELECT COUNT(*) AS messages_to_reassign
FROM messages
WHERE conversation_id IN (
    SELECT id FROM (
        SELECT id,
               ROW_NUMBER() OVER (PARTITION BY session_id ORDER BY created_at ASC, id ASC) AS rn
        FROM conversations
    ) ranked WHERE rn > 1
);


-- ---- MIGRATION (writes - review the preview output above first) ----------

BEGIN;

-- Step 1: reassign messages from duplicate rows to the row being kept
-- (the oldest row per session_id, by created_at then id as a tiebreak).
WITH ranked AS (
    SELECT id, session_id,
           ROW_NUMBER() OVER (PARTITION BY session_id ORDER BY created_at ASC, id ASC) AS rn,
           FIRST_VALUE(id) OVER (PARTITION BY session_id ORDER BY created_at ASC, id ASC) AS keep_id
    FROM conversations
),
duplicates AS (
    SELECT id AS dup_id, keep_id FROM ranked WHERE rn > 1
)
UPDATE messages
SET conversation_id = duplicates.keep_id
FROM duplicates
WHERE messages.conversation_id = duplicates.dup_id;

-- Step 2: delete the now-orphaned duplicate conversation rows (their
-- messages were reassigned in step 1, so nothing is lost to the
-- ON DELETE CASCADE here).
WITH ranked AS (
    SELECT id,
           ROW_NUMBER() OVER (PARTITION BY session_id ORDER BY created_at ASC, id ASC) AS rn
    FROM conversations
)
DELETE FROM conversations
WHERE id IN (SELECT id FROM ranked WHERE rn > 1);

-- Step 3: add the UNIQUE constraint, only if it doesn't already exist
-- (safe to re-run this script).
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conname = 'conversations_session_id_key'
    ) THEN
        ALTER TABLE conversations ADD CONSTRAINT conversations_session_id_key UNIQUE (session_id);
    END IF;
END $$;

-- Step 4: create/replace the atomic get-or-create function. CREATE OR
-- REPLACE is already idempotent.
CREATE OR REPLACE FUNCTION get_or_create_conversation(p_session_id UUID, p_user_id UUID)
RETURNS BIGINT AS $$
DECLARE
    v_id BIGINT;
BEGIN
    INSERT INTO conversations (session_id, user_id)
    VALUES (p_session_id, p_user_id)
    ON CONFLICT (session_id) DO UPDATE SET session_id = EXCLUDED.session_id
    RETURNING id INTO v_id;
    RETURN v_id;
END;
$$ LANGUAGE plpgsql;

COMMIT;
