-- migration/020_guard_deleted_product_formula.sql
-- Extend replace_product_formula with an is_deleted=false check under the
-- existing product row lock. The RPC signature, validation, atomic delete/insert
-- transaction, SECURITY INVOKER setting, and prior service_role-only grants stay intact.
-- Pre-check: migration 017-019 are already applied; this replaces the existing
-- integer-returning public.replace_product_formula(uuid, jsonb) without dropping it.
DO $$
BEGIN
    IF to_regprocedure('public.replace_product_formula(uuid,jsonb)') IS NULL THEN
        RAISE EXCEPTION 'ABORT 020: expected replace_product_formula(uuid,jsonb) is missing.';
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM information_schema.columns
         WHERE table_schema = 'public' AND table_name = 'products'
           AND column_name = 'is_deleted' AND data_type = 'boolean'
    ) THEN
        RAISE EXCEPTION 'ABORT 020: products.is_deleted boolean column is missing.';
    END IF;
END;
$$;

-- The start marker closes the race between claim recovery and Auth deletion.
-- Existing cancelling rows are conservatively marked ambiguous: their Auth
-- operation may already have started under the older application code.
ALTER TABLE public.profiles
    ADD COLUMN IF NOT EXISTS cancel_auth_started_at timestamptz;

UPDATE public.profiles
   SET cancel_auth_started_at = COALESCE(cancel_claimed_at, updated_at, now())
 WHERE status = 'cancelling'
   AND cancel_auth_started_at IS NULL;

ALTER TABLE public.profiles
    DROP CONSTRAINT IF EXISTS profiles_cancel_claim_consistency_check;

ALTER TABLE public.profiles
    ADD CONSTRAINT profiles_cancel_claim_consistency_check
    CHECK (
        (status = 'cancelling'
            AND cancel_claim_id IS NOT NULL
            AND cancel_claimed_at IS NOT NULL)
        OR
        (status IS DISTINCT FROM 'cancelling'
            AND cancel_claim_id IS NULL
            AND cancel_claimed_at IS NULL
            AND cancel_auth_started_at IS NULL)
    );

CREATE OR REPLACE FUNCTION public.replace_product_formula(
    p_product_id uuid,
    p_lines jsonb
)
RETURNS integer
LANGUAGE plpgsql
SECURITY INVOKER
SET search_path = public, pg_temp
AS $$
DECLARE
    v_lines    jsonb;
    v_elem     jsonb;
    v_idx      integer := 0;
    v_total    numeric := 0;
    v_locked   uuid;
    v_rm_id    text;
    v_pct_text text;
    v_pct      numeric;
    v_variant  text;
    v_inserted integer := 0;
BEGIN
    -- (1) Kunci baris produk induk. Dua penggantian formula untuk produk
    --     yang sama jadi berurutan, bukan saling menyela. Kunci diambil
    --     SEBELUM baris formula disentuh.
    SELECT p.id
      INTO v_locked
      FROM public.products p
     WHERE p.id = p_product_id
       AND p.is_deleted = false
     FOR UPDATE;

    IF v_locked IS NULL THEN
        RAISE EXCEPTION
            'Formula Bab 2: produk % tidak ditemukan atau sudah di Sampah, formula tidak disimpan.', p_product_id
            USING ERRCODE = 'P0002';
    END IF;

    -- (2) Bentuk payload harus berupa array baris dan tidak boleh kosong.
    v_lines := COALESCE(p_lines, '[]'::jsonb);

    IF jsonb_typeof(v_lines) <> 'array' THEN
        RAISE EXCEPTION
            'Formula Bab 2: data formula harus berupa daftar baris, tidak ada yang disimpan.'
            USING ERRCODE = '22023';
    END IF;

    IF jsonb_array_length(v_lines) = 0 THEN
        RAISE EXCEPTION
            'Formula Bab 2: tidak ada baris formula untuk disimpan, komposisi produk tidak diubah.'
            USING ERRCODE = '22023';
    END IF;

    -- (3) Validasi tiap baris. Semua error dilempar SEBELUM ada DELETE,
    --     jadi kalau validasi gagal tidak ada yang perlu di-rollback.
    FOR v_elem IN SELECT e.item FROM jsonb_array_elements(v_lines) AS e(item) LOOP
        v_idx := v_idx + 1;

        -- 3a. raw_material_id wajib ada dan harus UUID valid.
        v_rm_id := btrim(COALESCE(v_elem ->> 'raw_material_id', ''));

        IF v_rm_id = '' THEN
            RAISE EXCEPTION
                'Formula Bab 2: baris ke-% tidak punya bahan baku (raw_material_id kosong).', v_idx
                USING ERRCODE = '22023';
        END IF;

        BEGIN
            PERFORM v_rm_id::uuid;
        EXCEPTION WHEN others THEN
            RAISE EXCEPTION
                'Formula Bab 2: baris ke-% punya raw_material_id yang bukan UUID valid.', v_idx
                USING ERRCODE = '22023';
        END;

        -- 3b. percent_in_formula wajib ada, harus angka sederhana (bukan
        --     "1e5" / "abc" / kosong), dan tidak boleh negatif.
        v_pct_text := btrim(COALESCE(v_elem ->> 'percent_in_formula', ''));

        IF v_pct_text = '' THEN
            RAISE EXCEPTION
                'Formula Bab 2: baris ke-% tidak punya persentase (percent_in_formula kosong).', v_idx
                USING ERRCODE = '22023';
        END IF;

        IF v_pct_text !~ '^-?[0-9]+(\.[0-9]+)?$' THEN
            RAISE EXCEPTION
                'Formula Bab 2: baris ke-% punya persentase yang bukan angka sederhana '
                '(hanya boleh angka desimal, contoh 12.5).', v_idx
                USING ERRCODE = '22023';
        END IF;

        v_pct := v_pct_text::numeric;

        IF v_pct < 0 THEN
            RAISE EXCEPTION
                'Formula Bab 2: baris ke-% punya persentase negatif (%), '
                'persentase tidak boleh negatif.', v_idx, v_pct
                USING ERRCODE = '22023';
        END IF;

        v_total := v_total + v_pct;

        -- 3c. variant_id kalau ada harus UUID valid DAN milik raw_material_id
        --     pada baris yang sama (database adalah sumber kebenaran).
        v_variant := btrim(COALESCE(v_elem ->> 'variant_id', ''));

        IF v_variant <> '' THEN
            BEGIN
                PERFORM v_variant::uuid;
            EXCEPTION WHEN others THEN
                RAISE EXCEPTION
                    'Formula Bab 2: baris ke-% punya variant_id yang bukan UUID valid.', v_idx
                    USING ERRCODE = '22023';
            END;

            IF NOT EXISTS (
                SELECT 1
                  FROM public.raw_material_composition_variants v
                 WHERE v.id = v_variant::uuid
                   AND v.raw_material_id = v_rm_id::uuid
            ) THEN
                RAISE EXCEPTION
                    'Formula Bab 2: baris ke-% punya variant_id yang bukan milik bahan baku '
                    'pada baris itu.', v_idx
                    USING ERRCODE = '22023';
            END IF;
        END IF;
    END LOOP;

    -- (4) Total persentase harus tepat 100.0000% (toleransi 0.0001).
    IF abs(v_total - 100) > 0.0001 THEN
        RAISE EXCEPTION
            'Formula Bab 2: total persentase harus tepat 100.0000%%, total saat ini %. '
            'Formula tidak disimpan.', to_char(v_total, 'FM9999990.0000')
            USING ERRCODE = '22023';
    END IF;

    -- (5) Ganti atomik: DELETE + INSERT dalam satu transaksi (satu transaksi
    --     fungsi). Bila INSERT gagal, seluruh transaksi rollback sehingga
    --     formula lama tetap utuh.
    DELETE FROM public.product_formula_lines
     WHERE product_id = p_product_id;

    INSERT INTO public.product_formula_lines
        (product_id, raw_material_id, percent_in_formula, variant_id)
    SELECT p_product_id,
           btrim(COALESCE(e.item ->> 'raw_material_id', ''))::uuid,
           btrim(COALESCE(e.item ->> 'percent_in_formula', ''))::numeric,
           NULLIF(btrim(COALESCE(e.item ->> 'variant_id', '')), '')::uuid
      FROM jsonb_array_elements(v_lines) AS e(item);

    GET DIAGNOSTICS v_inserted = ROW_COUNT;

    -- (6) Balikan: jumlah baris formula yang ditulis (dipakai app untuk
    --     mencatat di audit log).
    RETURN v_inserted;
END;
$$;
COMMENT ON FUNCTION public.replace_product_formula(uuid, jsonb) IS
    'Atomically replace Bab II formula for an active product. Locks the product row and rejects missing or soft-deleted products before changing formula rows; validates UUIDs, variant ownership, non-negative percentages and 100.0000 total.';

-- Post-checks: preserve the RPC contract and make sure the active-product guard
-- is inside the row-locked function before any formula DELETE.
DO $$
DECLARE
    v_oid oid := to_regprocedure('public.replace_product_formula(uuid,jsonb)');
    v_definition text;
    v_prosecdef boolean;
    v_return text;
    v_public_execute boolean;
    v_argnames text[];
    v_bad_claims bigint;
BEGIN
    IF v_oid IS NULL THEN
        RAISE EXCEPTION 'POSTCHECK 020: RPC signature missing.';
    END IF;
    SELECT pg_get_functiondef(v_oid), p.prosecdef, pg_get_function_result(v_oid), p.proargnames,
           EXISTS (
               SELECT 1
                 FROM aclexplode(COALESCE(p.proacl, acldefault('f', p.proowner))) a
                WHERE a.grantee = 0 AND a.privilege_type = 'EXECUTE'
           )
      INTO v_definition, v_prosecdef, v_return, v_argnames, v_public_execute
      FROM pg_proc p WHERE p.oid = v_oid;
    IF v_return <> 'integer' OR v_prosecdef
       OR v_argnames[1] <> 'p_product_id' OR v_argnames[2] <> 'p_lines' THEN
        RAISE EXCEPTION 'POSTCHECK 020: RPC return type or SECURITY INVOKER contract changed.';
    END IF;
    IF position('p.is_deleted = false' in lower(v_definition)) = 0
       OR position('for update' in lower(v_definition)) = 0 THEN
        RAISE EXCEPTION 'POSTCHECK 020: locked active-product predicate missing.';
    END IF;
    IF has_function_privilege('service_role', v_oid, 'EXECUTE') IS NOT TRUE
       OR has_function_privilege('anon', v_oid, 'EXECUTE')
       OR has_function_privilege('authenticated', v_oid, 'EXECUTE')
       OR v_public_execute THEN
        RAISE EXCEPTION 'POSTCHECK 020: RPC execution privileges are not service_role-only.';
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
         WHERE conrelid = 'public.profiles'::regclass
           AND conname = 'profiles_cancel_claim_consistency_check'
           AND convalidated
    ) THEN
        RAISE EXCEPTION 'POSTCHECK 020: invite cancellation claim constraint missing or unvalidated.';
    END IF;
    SELECT count(*) INTO v_bad_claims
      FROM public.profiles
     WHERE (status = 'cancelling'
                AND (cancel_claim_id IS NULL OR cancel_claimed_at IS NULL))
        OR (status IS DISTINCT FROM 'cancelling'
                AND (cancel_claim_id IS NOT NULL OR cancel_claimed_at IS NOT NULL
                     OR cancel_auth_started_at IS NOT NULL));
    IF v_bad_claims <> 0 THEN
        RAISE EXCEPTION 'POSTCHECK 020: found % inconsistent cancellation claim rows.', v_bad_claims;
    END IF;
END;
$$;

SELECT p.oid::regprocedure AS rpc_signature,
       pg_get_function_result(p.oid) AS return_type,
       p.prosecdef AS security_definer,
       has_function_privilege('service_role', p.oid, 'EXECUTE') AS service_role_execute,
       has_function_privilege('anon', p.oid, 'EXECUTE') AS anon_execute,
       has_function_privilege('authenticated', p.oid, 'EXECUTE') AS authenticated_execute
  FROM pg_proc p
 WHERE p.oid = to_regprocedure('public.replace_product_formula(uuid,jsonb)');

