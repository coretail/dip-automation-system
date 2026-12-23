-- 019_profile_cancel_claim_ownership.sql
-- Durable, cross-worker ownership for Auth invite cancellation (PR #148).
--
-- A cancelling profile is never claimed by a second request. A UUID fencing
-- token identifies the sole request that may complete or compensate its claim.
-- Ambiguous Auth outcomes stay cancelling. Recovery only removes a profile after
-- a separate Auth lookup proves that the Auth user is absent; it never retries
-- delete_user and therefore cannot overlap an in-flight/uncertain delete.

-- PRE-CHECK (read only)
SELECT conname, pg_get_constraintdef(oid) AS definition
  FROM pg_constraint
 WHERE conrelid = 'public.profiles'::regclass AND contype = 'c'
 ORDER BY conname;

SELECT status, count(*) FROM public.profiles GROUP BY status ORDER BY status;

SELECT lower(invited_email) AS email_key, count(*) AS duplicate_rows
  FROM public.profiles
 WHERE status IN ('pending', 'cancelling') AND invited_email IS NOT NULL
 GROUP BY lower(invited_email)
HAVING count(*) > 1;

SELECT column_name, data_type
  FROM information_schema.columns
 WHERE table_schema = 'public' AND table_name = 'profiles'
   AND column_name IN ('cancel_claim_id', 'cancel_claimed_at')
 ORDER BY column_name;

BEGIN;

ALTER TABLE public.profiles
    ADD COLUMN IF NOT EXISTS cancel_claim_id uuid,
    ADD COLUMN IF NOT EXISTS cancel_claimed_at timestamptz;

DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM public.profiles
         WHERE status IN ('pending', 'cancelling') AND invited_email IS NOT NULL
         GROUP BY lower(invited_email)
        HAVING count(*) > 1
    ) THEN
        RAISE EXCEPTION 'ABORT 019: duplicate pending/cancelling invited_email values must be reconciled first.';
    END IF;
END $$;

-- Keep unresolved cancelling invitations in the duplicate-email guard.
DROP INDEX IF EXISTS public.idx_profiles_invited_email_pending_unique;
CREATE UNIQUE INDEX idx_profiles_invited_email_pending_unique
    ON public.profiles (lower(invited_email))
    WHERE status IN ('pending', 'cancelling') AND invited_email IS NOT NULL;

-- Preserve any cancelling rows created under migration 018 as owned, stale
-- claims. They require Auth reconciliation and must never be silently reclaimed.
UPDATE public.profiles
   SET cancel_claim_id = coalesce(cancel_claim_id, gen_random_uuid()),
       cancel_claimed_at = coalesce(cancel_claimed_at, updated_at, now())
 WHERE status = 'cancelling'
   AND (cancel_claim_id IS NULL OR cancel_claimed_at IS NULL);

CREATE UNIQUE INDEX IF NOT EXISTS idx_profiles_cancel_claim_id_unique
    ON public.profiles (cancel_claim_id)
    WHERE cancel_claim_id IS NOT NULL;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
         WHERE conrelid = 'public.profiles'::regclass
           AND conname = 'profiles_cancel_claim_consistency_check'
    ) THEN
        ALTER TABLE public.profiles
            ADD CONSTRAINT profiles_cancel_claim_consistency_check
            CHECK (
                (status = 'cancelling'
                    AND cancel_claim_id IS NOT NULL
                    AND cancel_claimed_at IS NOT NULL)
                OR
                (status IS DISTINCT FROM 'cancelling'
                    AND cancel_claim_id IS NULL
                    AND cancel_claimed_at IS NULL)
            );
    END IF;
END $$;

COMMENT ON COLUMN public.profiles.cancel_claim_id IS
    'UUID fencing token owning the sole in-flight or unresolved invite cancellation.';
COMMENT ON COLUMN public.profiles.cancel_claimed_at IS
    'Time the cancellation claim was acquired; informational only and never used to reclaim an ambiguous Auth operation.';

COMMIT;

-- POST-CHECK (read only)
SELECT conname, pg_get_constraintdef(oid) AS definition
  FROM pg_constraint
 WHERE conrelid = 'public.profiles'::regclass
   AND conname = 'profiles_cancel_claim_consistency_check';

SELECT indexname, indexdef
  FROM pg_indexes
 WHERE schemaname = 'public'
   AND tablename = 'profiles'
   AND indexname = 'idx_profiles_cancel_claim_id_unique';

SELECT status,
       count(*) AS rows,
       count(*) FILTER (WHERE cancel_claim_id IS NOT NULL) AS claimed_rows,
       count(*) FILTER (WHERE cancel_claimed_at IS NOT NULL) AS timestamped_rows
  FROM public.profiles
 GROUP BY status
 ORDER BY status;

-- Rollback only after application code is reverted and all cancelling rows
-- have been reconciled. Then drop the constraint, index and two columns.
