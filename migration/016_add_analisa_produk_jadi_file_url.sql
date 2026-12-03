-- =====================================================================
-- 016_add_analisa_produk_jadi_file_url.sql
--
-- Menambah kolom `analisa_produk_jadi_file_url` (text, nullable, tanpa
-- default, tanpa CHECK) ke public.products — konsisten dengan kolom
-- `*_file_url` lain di public.products.
--
-- Tujuan: menyediakan slot upload PDF "5. Analisa Produk Jadi" (CoA
-- Produk Jadi) khusus produk PT Erfi pada tab Bab 3 form edit produk
-- (app/templates/edit_product.html, app/products_routes.py) serta
-- checklist & merge PDF Bab 3 (app/dip_documents.py).
--
-- Nomor 016: 009 sengaja TIDAK dipakai (dicadangkan untuk migrasi lain);
-- 015 adalah migrasi terakhir sebelum ini.
--
-- Backward-compatible: kolom nullable tanpa default dan tanpa backfill,
-- jadi kode lama yang tidak mengirim analisa_produk_jadi_file_url tetap
-- bisa membaca/menulis public.products.
--
-- URUTAN WAJIB:
--   1. Jalankan di STAGING lebih dulu, baca hasil PRE-CHECK (langkah 0)
--      dan POST-CHECK (langkah 2), verifikasi E2E staging, baru PRODUKSI.
--   2. SQL 016 harus selesai di staging dan produksi SEBELUM merge/deploy
--      kode yang menulis/menghapus kolom ini (PR feat/bab3-erfi-analisa-produk-jadi).
--
-- ROLLBACK (bila diperlukan):
--   ALTER TABLE public.products DROP COLUMN IF EXISTS analisa_produk_jadi_file_url;
-- =====================================================================

-- ---------------------------------------------------------------------------
-- 0. PRE-CHECK (read-only). Baca hasilnya sebelum lanjut.
-- ---------------------------------------------------------------------------
SELECT count(*) AS total_products
FROM public.products;

-- Kolom belum ada saat pertama dijalankan (0 baris = belum ada):
SELECT column_name, data_type, is_nullable, column_default
FROM information_schema.columns
WHERE table_schema = 'public'
  AND table_name = 'products'
  AND column_name = 'analisa_produk_jadi_file_url';

-- ---------------------------------------------------------------------------
-- 1. DDL idempotent + reload schema PostgREST.
-- ---------------------------------------------------------------------------
ALTER TABLE public.products
    ADD COLUMN IF NOT EXISTS analisa_produk_jadi_file_url text;

NOTIFY pgrst, 'reload schema';

-- ---------------------------------------------------------------------------
-- 2. POST-CHECK (read-only). Kolom harus text, nullable, tanpa default.
-- ---------------------------------------------------------------------------
SELECT column_name, data_type, is_nullable, column_default
FROM information_schema.columns
WHERE table_schema = 'public'
  AND table_name = 'products'
  AND column_name = 'analisa_produk_jadi_file_url';
