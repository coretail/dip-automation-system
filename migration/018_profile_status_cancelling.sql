-- =====================================================================
-- 018_profile_status_cancelling.sql
--
-- Menambah nilai status 'cancelling' pada CHECK public.profiles.status
-- (sebelumnya hanya 'pending' | 'active', lihat migrasi 015).
--
-- Latar belakang (temuan review PR #148, P2-2):
--   POST /admin/users/cancel-invite membaca status profil ('pending'), lalu
--   memanggil Supabase Auth admin.delete_user. Di antara pembacaan dan
--   penghapusan itu, POST /activate bisa lebih dulu mengubah status menjadi
--   'active' dan menyetel password. Pembatalan lalu MENGHAPUS AKUN YANG SUDAH
--   AKTIF, karena tidak ada klaim atomik sebelum operasi Auth.
--
-- Perbaikan di aplikasi: pembatalan lebih dulu MENGKLAIM undangan lewat satu
-- UPDATE bersyarat (pending -> cancelling, dengan pembanding updated_at).
-- Satu statement UPDATE bersifat atomik di Postgres: bila aktivasi sudah
-- mengubah baris menjadi 'active', klaim pembatalan mengenai 0 baris dan
-- pembatalan ditolak; bila pembatalan menang, klaim aktivasi
-- (UPDATE ... WHERE status = 'pending') mengenai 0 baris dan aktivasi gagal
-- SEBELUM password disetel. Setelah klaim dipegang, baru akun Auth dihapus;
-- bila penghapusan gagal, klaim dikembalikan ke 'pending' (kompensasi).
--
-- SEBELUM file ini dijalankan, klaim pembatalan gagal pada CHECK constraint
-- (fail-safe: tidak ada perubahan data) dan admin melihat "pembatalan gagal".
-- URUTAN WAJIB: STAGING -> baca hasil staging -> PRODUKSI -> baru deploy kode.
--
-- EKSEKUSI: DILARANG dijalankan agen. WAJIB manual oleh pemilik repo via
--           Supabase SQL Editor (staging dulu). TIDAK BOLEH lewat pipeline
--           otomatis (mis. supabase db push).
-- =====================================================================

-- --- 0. PRE-CHECK (SELECT saja) ---------------------------------------------
-- 0a. Definisi CHECK status saat ini (harus memuat 'pending' dan 'active'):
SELECT conname, pg_get_constraintdef(oid) AS definisi
  FROM pg_constraint
 WHERE conrelid = 'public.profiles'::regclass
   AND contype = 'c'
   AND pg_get_constraintdef(oid) ILIKE '%status%';

-- 0b. Sebaran status sekarang (tidak boleh ada nilai di luar pending/active):
SELECT status, count(*) FROM public.profiles GROUP BY status ORDER BY status;

-- 0c. Index unik undangan pending (harus tetap hanya untuk status = 'pending'):
SELECT indexname, indexdef
  FROM pg_indexes
 WHERE schemaname = 'public'
   AND tablename = 'profiles'
   AND indexdef ILIKE '%invited_email%';

BEGIN;

-- --- 1. Perluas CHECK (satu transaksi, idempotent) --------------------------
DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM public.profiles
         WHERE status IS NOT NULL
           AND status NOT IN ('pending', 'active')
    ) THEN
        RAISE EXCEPTION 'ABORT 018: ada status di luar pending/active. Bersihkan dulu (lihat pre-check 0b).';
    END IF;
END $$;

ALTER TABLE public.profiles DROP CONSTRAINT IF EXISTS profiles_status_check;
ALTER TABLE public.profiles
    ADD CONSTRAINT profiles_status_check
    CHECK (status IN ('pending', 'active', 'cancelling'));

COMMENT ON COLUMN public.profiles.status IS
    'active | pending (menunggu aktivasi undangan) | cancelling (pembatalan '
    'undangan sedang berjalan; klaim atomik sebelum akun Auth dihapus).';

COMMIT;

-- --- 2. VERIFIKASI (SELECT saja) --------------------------------------------
SELECT conname, pg_get_constraintdef(oid) AS definisi
  FROM pg_constraint
 WHERE conrelid = 'public.profiles'::regclass
   AND conname = 'profiles_status_check';
-- Harapan: CHECK ((status = ANY (ARRAY['pending'::text, 'active'::text, 'cancelling'::text])))

-- --- 3. ROLLBACK (bila perlu; kembalikan kode aplikasi lebih dulu dan pastikan
--        tidak ada baris 'cancelling': UPDATE public.profiles SET status='pending'
--        WHERE status='cancelling'; lalu ulangi CHECK lama) -------------------
-- BEGIN;
-- UPDATE public.profiles SET status = 'pending' WHERE status = 'cancelling';
-- ALTER TABLE public.profiles DROP CONSTRAINT IF EXISTS profiles_status_check;
-- ALTER TABLE public.profiles
--     ADD CONSTRAINT profiles_status_check CHECK (status IN ('pending', 'active'));
-- COMMIT;
