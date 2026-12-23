-- =====================================================================
-- 017_atomic_raw_material_variant_ops.sql
--
-- Menyediakan dua fungsi Postgres yang menjalankan operasi varian bahan baku
-- secara ATOMIK dengan baris induk terkunci (SELECT ... FOR UPDATE):
--   public.delete_raw_material_variant(p_raw_material_id, p_variant_id)
--   public.set_default_raw_material_variant(p_raw_material_id, p_variant_id)
--
-- Latar belakang (temuan review PR #148, P2-1):
--   app/raw_materials_routes.py memeriksa "masih ada > 1 varian" lewat SELECT,
--   lalu menghapus varian lewat DELETE terpisah. Dua request bersamaan yang
--   menghapus varian BERBEDA milik bahan baku yang sama (mis. varian A dan B,
--   hanya dua varian) sama-sama melihat 2 varian, sama-sama lolos guard, dan
--   keduanya terhapus: bahan baku tersisa TANPA varian. Promosi default
--   sesudah penghapusan dan set-default ("unset semua lalu set satu") juga
--   dua langkah terpisah, sehingga bisa menyisakan 0 default atau gagal di
--   unique index "tepat 1 default".
--
-- SESUDAH file ini dieksekusi, route di app/raw_materials_routes.py:
--   - POST /raw-materials/{rm_id}/variants/{variant_id}/delete
--   - POST /raw-materials/{rm_id}/variants/{variant_id}/set-default
--   memanggil fungsi ini sebagai SATU-SATUNYA jalur tulis. TIDAK ada fallback
--   ke DELETE/UPDATE manual (pola yang sama dengan migrasi 010 dan 013):
--   bila fungsi belum ada atau gagal, transaksi rollback, data tidak berubah,
--   dan pengguna diberi tahu.
--
-- URUTAN WAJIB: STAGING -> baca hasil staging -> PRODUKSI -> baru deploy kode.
--   Sebelum file ini dijalankan, hapus varian dan set-default GAGAL dengan
--   pesan error (fail-safe, tidak ada perubahan data).
--
-- EKSEKUSI: hanya staging dulu dan hanya dengan otorisasi pemilik repo pada
-- sesi berjalan. Untuk PR #148, Management API diizinkan khusus ke staging.
-- Tidak memakai pipeline migrasi otomatis (mis. supabase db push).
--
-- Struktur yang dipakai (disimpulkan dari kode per 2026-12-21; BELUM
-- terverifikasi via information_schema karena agen tidak punya akses DB —
-- jalankan pre-check 0c lebih dulu):
--   public.raw_materials                       id uuid
--   public.raw_material_composition_variants   id uuid, raw_material_id uuid,
--                                              nama_varian text,
--                                              is_default boolean,
--                                              created_at timestamptz
--   public.raw_material_components             variant_id uuid (nullable)
--   public.product_formula_lines               variant_id uuid, product_id uuid
--   public.products                            id uuid, nama_produk text
--
-- Nilai kembalian (jsonb) — kunci "result":
--   delete: deleted | not_found | last_variant | in_use
--           (+ "promoted_variant_id" bila default dipindahkan,
--            + "products" = daftar nama produk (maks 4) untuk in_use)
--   set-default: updated | not_found
-- Bahan baku induk yang tidak ada -> exception ERRCODE P0002.
-- =====================================================================

-- --- 0. PRE-CHECK (SELECT saja, tidak mengubah apa pun) -------------------
-- 0a. Bahan baku yang SUDAH bermasalah (0 varian, atau default != 1). Baca
--     hasilnya; perbaiki manual sebelum fungsi dipakai bila ada baris.
SELECT r.id AS raw_material_id,
       count(v.id)                                  AS jumlah_varian,
       count(v.id) FILTER (WHERE v.is_default)       AS jumlah_default
  FROM public.raw_materials r
  LEFT JOIN public.raw_material_composition_variants v ON v.raw_material_id = r.id
 GROUP BY r.id
HAVING count(v.id) = 0
    OR count(v.id) FILTER (WHERE v.is_default) <> 1
 ORDER BY r.id;

-- 0b. Apakah fungsi sudah ada? (tanpa baris = belum ada)
SELECT p.proname,
       pg_get_function_identity_arguments(p.oid) AS argumen
  FROM pg_proc p
  JOIN pg_namespace n ON n.oid = p.pronamespace
 WHERE n.nspname = 'public'
   AND p.proname IN ('delete_raw_material_variant', 'set_default_raw_material_variant');

-- 0c. Kolom yang dibutuhkan harus ada.
SELECT table_name, column_name, data_type
  FROM information_schema.columns
 WHERE table_schema = 'public'
   AND (   (table_name = 'raw_material_composition_variants'
            AND column_name IN ('id', 'raw_material_id', 'nama_varian', 'is_default', 'created_at'))
        OR (table_name = 'raw_material_components' AND column_name = 'variant_id')
        OR (table_name = 'product_formula_lines'   AND column_name IN ('variant_id', 'product_id')))
 ORDER BY table_name, column_name;

-- 0d. Index/constraint unik "tepat 1 default" yang SUDAH ada (nama apa pun):
SELECT indexname, indexdef
  FROM pg_indexes
 WHERE schemaname = 'public'
   AND tablename = 'raw_material_composition_variants'
   AND indexdef ILIKE '%is_default%';

BEGIN;

-- --- 1. Hapus varian (atomik) ---------------------------------------------
DROP FUNCTION IF EXISTS public.delete_raw_material_variant(uuid, uuid);

CREATE FUNCTION public.delete_raw_material_variant(
    p_raw_material_id uuid,
    p_variant_id uuid
)
RETURNS jsonb
LANGUAGE plpgsql
SECURITY INVOKER
SET search_path = public, pg_temp
AS $$
DECLARE
    v_locked      uuid;
    v_variant_id  uuid;
    v_was_default boolean;
    v_count       integer;
    v_products    jsonb;
    v_promoted    uuid;
BEGIN
    -- (1) Kunci baris bahan baku induk. Semua operasi varian untuk bahan baku
    --     yang sama berantre di sini; bahan baku lain tidak terpengaruh.
    SELECT r.id INTO v_locked
      FROM public.raw_materials r
     WHERE r.id = p_raw_material_id
     FOR UPDATE;

    IF v_locked IS NULL THEN
        RAISE EXCEPTION
            'Varian RM: bahan baku % tidak ditemukan, varian tidak diubah.', p_raw_material_id
            USING ERRCODE = 'P0002';
    END IF;

    -- (2) Varian harus milik bahan baku ini.
    SELECT v.id, coalesce(v.is_default, false)
      INTO v_variant_id, v_was_default
      FROM public.raw_material_composition_variants v
     WHERE v.id = p_variant_id
       AND v.raw_material_id = p_raw_material_id
     FOR UPDATE;

    IF v_variant_id IS NULL THEN
        RETURN jsonb_build_object('result', 'not_found');
    END IF;

    -- (3) Minimal satu varian harus tersisa. Dihitung SETELAH lock, jadi
    --     penghapusan bersamaan yang lain sudah ter-commit dan terlihat.
    SELECT count(*) INTO v_count
      FROM public.raw_material_composition_variants v
     WHERE v.raw_material_id = p_raw_material_id;

    IF v_count <= 1 THEN
        RETURN jsonb_build_object('result', 'last_variant');
    END IF;

    -- (4) Tolak bila masih dipakai eksplisit di formula produk.
    SELECT coalesce(jsonb_agg(x.nama_produk), '[]'::jsonb)
      INTO v_products
      FROM (
            SELECT DISTINCT p.nama_produk
              FROM public.product_formula_lines l
              JOIN public.products p ON p.id = l.product_id
             WHERE l.variant_id = p_variant_id
             ORDER BY p.nama_produk
             LIMIT 4
           ) x;

    IF EXISTS (SELECT 1 FROM public.product_formula_lines l WHERE l.variant_id = p_variant_id) THEN
        RETURN jsonb_build_object('result', 'in_use', 'products', v_products);
    END IF;

    -- (5) Hapus komponen milik varian, lalu variannya.
    DELETE FROM public.raw_material_components WHERE variant_id = p_variant_id;
    DELETE FROM public.raw_material_composition_variants WHERE id = p_variant_id;

    -- (6) Pertahankan invarian "tepat 1 default": bila tidak ada default
    --     tersisa, promosikan varian tertua.
    IF NOT EXISTS (
        SELECT 1 FROM public.raw_material_composition_variants v
         WHERE v.raw_material_id = p_raw_material_id AND v.is_default
    ) THEN
        UPDATE public.raw_material_composition_variants
           SET is_default = true
         WHERE id = (
               SELECT v.id FROM public.raw_material_composition_variants v
                WHERE v.raw_material_id = p_raw_material_id
                ORDER BY v.created_at, v.id
                LIMIT 1
         )
        RETURNING id INTO v_promoted;
    END IF;

    RETURN jsonb_build_object(
        'result', 'deleted',
        'was_default', v_was_default,
        'promoted_variant_id', v_promoted
    );
END;
$$;

COMMENT ON FUNCTION public.delete_raw_material_variant(uuid, uuid) IS
    'Hapus satu varian bahan baku secara atomik (baris bahan baku induk dikunci '
    'FOR UPDATE): menjaga minimal 1 varian tersisa, menolak varian yang masih '
    'dipakai formula, dan menjaga tepat 1 default. Mengembalikan jsonb {result,...}.';

-- --- 2. Set default (atomik) ----------------------------------------------
DROP FUNCTION IF EXISTS public.set_default_raw_material_variant(uuid, uuid);

CREATE FUNCTION public.set_default_raw_material_variant(
    p_raw_material_id uuid,
    p_variant_id uuid
)
RETURNS jsonb
LANGUAGE plpgsql
SECURITY INVOKER
SET search_path = public, pg_temp
AS $$
DECLARE
    v_locked     uuid;
    v_variant_id uuid;
BEGIN
    SELECT r.id INTO v_locked
      FROM public.raw_materials r
     WHERE r.id = p_raw_material_id
     FOR UPDATE;

    IF v_locked IS NULL THEN
        RAISE EXCEPTION
            'Varian RM: bahan baku % tidak ditemukan, default tidak diubah.', p_raw_material_id
            USING ERRCODE = 'P0002';
    END IF;

    SELECT v.id INTO v_variant_id
      FROM public.raw_material_composition_variants v
     WHERE v.id = p_variant_id
       AND v.raw_material_id = p_raw_material_id;

    IF v_variant_id IS NULL THEN
        RETURN jsonb_build_object('result', 'not_found');
    END IF;

    -- Lepas default lama dulu, baru set yang baru (aman terhadap unique index
    -- "tepat 1 default"); keduanya dalam satu transaksi di bawah lock induk.
    UPDATE public.raw_material_composition_variants
       SET is_default = false
     WHERE raw_material_id = p_raw_material_id
       AND is_default
       AND id <> p_variant_id;

    UPDATE public.raw_material_composition_variants
       SET is_default = true
     WHERE id = p_variant_id
       AND NOT coalesce(is_default, false);

    RETURN jsonb_build_object('result', 'updated');
END;
$$;

COMMENT ON FUNCTION public.set_default_raw_material_variant(uuid, uuid) IS
    'Jadikan satu varian sebagai default bahan baku secara atomik (baris bahan '
    'baku induk dikunci FOR UPDATE). Mengembalikan jsonb {result}.';

-- --- 3. Hak akses (pola yang sama seperti migrasi 010 dan 013) ------------
REVOKE ALL ON FUNCTION public.delete_raw_material_variant(uuid, uuid) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.delete_raw_material_variant(uuid, uuid) FROM anon, authenticated;
GRANT EXECUTE ON FUNCTION public.delete_raw_material_variant(uuid, uuid) TO service_role;

REVOKE ALL ON FUNCTION public.set_default_raw_material_variant(uuid, uuid) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.set_default_raw_material_variant(uuid, uuid) FROM anon, authenticated;
GRANT EXECUTE ON FUNCTION public.set_default_raw_material_variant(uuid, uuid) TO service_role;

COMMIT;

-- Minta PostgREST memuat ulang cache skema.
NOTIFY pgrst, 'reload schema';

-- --- 4. VERIFIKASI (SELECT saja) --------------------------------------------
SELECT p.proname,
       pg_get_function_identity_arguments(p.oid) AS argumen,
       pg_get_function_result(p.oid)              AS hasil,
       p.prosecdef                                 AS security_definer,
       p.proconfig                                 AS search_path,
       p.proacl                                    AS hak_akses
  FROM pg_proc p
  JOIN pg_namespace n ON n.oid = p.pronamespace
 WHERE n.nspname = 'public'
   AND p.proname IN ('delete_raw_material_variant', 'set_default_raw_material_variant')
 ORDER BY p.proname;

-- --- 5. REHEARSAL (opsional, SELALU rollback; staging saja) -----------------
-- Dua sesi SQL Editor: sesi 1 BEGIN; panggil delete_raw_material_variant(...)
-- untuk varian A (jangan COMMIT dulu); sesi 2 panggil untuk varian B pada
-- bahan baku yang sama -> sesi 2 MENUNGGU lock. COMMIT sesi 1; sesi 2 lalu
-- melihat tinggal 1 varian dan mengembalikan {"result":"last_variant"}.

-- --- 6. ROLLBACK (bila perlu; kode aplikasi harus dikembalikan lebih dulu) --
-- DROP FUNCTION IF EXISTS public.delete_raw_material_variant(uuid, uuid);
-- DROP FUNCTION IF EXISTS public.set_default_raw_material_variant(uuid, uuid);
