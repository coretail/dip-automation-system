# Laporan Audit Kesiapan Migrasi Storage: Supabase Storage ke Cloudflare R2

**Repositori:** `coretail/dip-automation-system` (audit awal `585f152`; diperbarui pasca-merge PR #118–#123 di `0d3a88d`)  
**Tanggal Pemeriksaan:** 30 November 2026  
**Kesimpulan Umum:** **Siap (GO) untuk cutover ke `STORAGE_BACKEND=r2` (Tahap C)** — seluruh temuan kode di Bagian 2 sudah diperbaiki dan ter-merge ke `main` (PR [#118](https://github.com/coretail/dip-automation-system/pull/118)–[#123](https://github.com/coretail/dip-automation-system/pull/123)), gladi & rollback staging lulus, akses jaringan `r2.dev` terverifikasi, serta verifikasi produksi read-only bersih (`FAIL=0`, `MISSING=0`). Menunggu jendela cutover **Jumat, 4 Desember 2026 pukul 15:00 WIB**.

## 1. Komponen yang Sudah Siap

| Komponen | Lokasi | Status | Ringkasan Verifikasi |
| :--- | :--- | :---: | :--- |
| **Abstraksi Object Storage** | `app/object_store.py` | Siap | Seluruh pemanggilan `.storage.from_()` di `app/` sudah terpusat di satu modul (0 bypass langsung di router). Mendukung mode `supabase`, `dual`, dan `r2`, isolasi `R2_BUCKET_SUFFIX` (`""` prod / `"-stg"` staging), serta `boto3==1.43.115` sudah dipin di `requirements.txt`. |
| **SSRF Guard & Fetch DIP** | `app/safe_fetch.py`, `app/dip_documents.py` | Siap | `build_allowed_hosts` otomatis memasukkan host dari `R2_PUBLIC_BASES` dan endpoint presigned `<R2_ACCOUNT_ID>.r2.cloudflarestorage.com`. Seluruh fetch PDF Bab I–IV di `app/dip_documents.py` sudah memakai `fetch_storage_bytes`. |
| **Lampiran Privat** | `app/product_attachments_routes.py` | Siap | Bucket privat `product-attachments` menyimpan path mentah (`file_path`, bukan URL absolut) sehingga tidak memerlukan backfill URL. Preview memakai `object_store.signed_urls` (presigned SigV4 di R2). |
| **Portal Publik DIP** | `app/dip_public.py` | Siap | Tautan dokumen di `/dip/{slug}` dikonversi lewat `parse_storage_url` + `object_store.signed_url` (fail-closed) sehingga kompatibel dengan URL R2. |
| **Perbaikan Bug E-05 (`unquote`)** | `app/object_store.py:200,219` | Siap | `parse_storage_url` sudah memanggil `unquote(...)` untuk format URL Supabase maupun R2 (catatan dokumentasi sudah diselaraskan di PR #123). |
| **Skema Baru (`011`–`015`)** | `migration/011`–`015*.sql` | Siap | Kolom `profiles.avatar_path` (migrasi 011) belum dipakai di route dan didesain path-only (tanpa host URL) sehingga tidak menambah beban backfill. |
| **Toolkit Migrasi & Unit Test** | `migration/verify_r2_readiness.py`, `migration/backfill_r2_urls.py`, `tests/test_storage_r2.py` | Siap | Skrip verifikasi read-only dan backfill idempoten (dry-run default + `--precheck`) sudah tersedia. Hasil eksekusi `tests/test_storage_r2.py`: **6/6 kelompok test lulus**. |

## 2. Temuan Codebase yang Perlu Diperbaiki (Sudah Selesai di PR #118–#122)

| Prioritas | Lokasi | Temuan | Dampak | Status & Perbaikan |
| :--- | :--- | :--- | :--- | :--- |
| **Tinggi (Blocker)** | `app/efek_samping.py` | Handler `delete_monitoring_efek_samping` mem-parsing URL secara manual memakai `marker = "/raw-material-docs/"` alih-alih `object_store.parse_storage_url(file_url)`. | URL R2 tidak mengandung `"/raw-material-docs/"` sehingga objek PDF di R2 gagal terhapus (orphan). | **Selesai (PR #118)** — memakai `object_store.parse_storage_url(file_url)` + validasi bucket `raw-material-docs`, prefix `products/{product_id}/`, dan anti-traversal (`..`, `\`). |
| **Sedang** | `app/object_store.py` | `remove_from_all_backends` selalu menghapus ke Supabase sekaligus R2 tanpa melihat `STORAGE_BACKEND`. | Saat bucket Supabase dihapus di masa depan, error bucket hilang dicatat `outcome="failed"` + `storage_repair`. | **Selesai (PR #119)** — saat `STORAGE_BACKEND=r2`, penghapusan Supabase dilewati (`skipped=True`, tanpa `storage_repair`); mode `dual`/`supabase` tetap sama. |
| **Sedang** | `migration/audit_storage.py` | Memanggil `parse_storage_url(str(raw))` tanpa meneruskan `public_bases` dari file env yang dibaca skrip. | Berisiko memuat `app.config.settings` (`env_guard`) dan gagal mengenali URL R2. | **Selesai (PR #121)** — helper `parse_public_bases(env_values)` menormalkan suffix `-stg` dan meneruskan `public_bases=` ke `parse_storage_url`. |
| **Sedang** | `app/efek_samping.py` | Pengunduhan PDF lama sebelum append masih memakai `httpx.AsyncClient().get(existing_url)` langsung. | Tidak konsisten dengan standar allowlist host SSRF (`AGENTS.md` / E-04). | **Selesai (PR #120)** — dipindahkan ke `app.safe_fetch.fetch_storage_bytes`. |
| **Rendah** | `app/templates/base.html` & template PDF | Selector cache-buster belum memakai penanda eksplisit untuk tautan/iframe PDF internal. | Jika memakai custom domain, tautan PDF di-upsert in-place bisa terkena cache browser. | **Selesai (PR #122)** — penambahan atribut `data-storage-pdf` pada tautan/iframe PDF internal + guard `dataset.cacheBusted`. |

## 3. Prasyarat Infrastruktur & Jaringan (Non-Kode) — Terverifikasi 30 November 2026

* **Domain Publik R2 (`pub-*.r2.dev`):** Per keputusan pemilik repo (30 Nov 2026), produksi tetap menggunakan `pub-*.r2.dev` (tanpa custom domain). DNS sudah dikonfigurasi di masing-masing PC kantor, dan akses PDF `pub-*.r2.dev` sudah diuji langsung dari **LAN, Wi-Fi kantor, dan data seluler** (semuanya terbuka normal). Probe CORS untuk origin `https://dip-automation-system.onrender.com` pada `verify_r2_readiness.py` juga lulus (`sample=30; non_200_or_no_type=0; tanpa CORS=0`).
* **Kesehatan Mode `dual` di Produksi:** Dari log Render service `dip-automation-system` pada 30 Nov 2026 (hingga 12:01 WIB), tercatat **`storage_repair`: 0** (bahkan dalam 30 hari terakhir pada log tersimpan) dan **`storage_r2_ok`: 11** (`op=upload`: `legal-documents` 4, `raw-material-docs` 7).
* **Isolasi Suffix Bucket:** Produksi `R2_BUCKET_SUFFIX=` (kosong), sedangkan staging `R2_BUCKET_SUFFIX=-stg`.

## 4. Checklist Eksekusi Cutover & Pengosongan Bucket Supabase

### Tahap A — Pra-Cutover (Kode, Gladi Staging, & Jaringan)
- [x] Perbaiki seluruh temuan kode & sinkronisasi dokumentasi (PR [#118](https://github.com/coretail/dip-automation-system/pull/118)–[#123](https://github.com/coretail/dip-automation-system/pull/123) sudah ter-merge ke `main`).
- [x] Jalankan unit test storage (`tests/test_storage_r2.py`), CI `quality` lolos, serta gladi cutover & rollback di staging (`e2e_upload_staging.py` 8/8 PASS, live probe PR-1 s.d. PR-5 hijau).
- [x] Tetapkan base URL publik R2 (`pub-*.r2.dev`), verifikasi buka PDF dari LAN, Wi-Fi kantor, dan data seluler, serta lolos probe CORS.

### Tahap B — Sinkronisasi & Verifikasi Live Produksi (Read-Only)
- [x] Jalankan `rclone copy` (tanpa delete) + `rclone check` pada 3 bucket produksi (`legal-documents` 155 file, `raw-material-docs` 1041 file, `product-attachments` 28 file — semua `0 differences found`).
- [x] Jalankan skrip verifikasi kesiapan (read-only):
  ```bash
  python migration/verify_r2_readiness.py --env prod --expect-suffix "" --origin https://dip-automation-system.onrender.com
  ```
- [x] Pastikan `FAIL=0` (hasil: `SIAP untuk STORAGE_BACKEND=r2; FAIL=0; WARN=20`; `audit_storage.py --env prod` `MISSING=0`, `ORPHAN=14`; dry-run backfill `MISSING=0` untuk 414 baris URL Supabase).

### Tahap C — Cutover (Dijadwalkan Jumat, 4 Desember 2026 pukul 15:00 WIB)
- [ ] Umumkan jeda upload (±30 menit), lalu jalankan `rclone copy` + `rclone check` terakhir.
- [ ] Jalankan backfill mode dry-run beserta precheck keberadaan seluruh objek di R2:
  ```bash
  python migration/backfill_r2_urls.py --env prod --target r2 --precheck
  ```
- [ ] Jika `MISSING=0`, jalankan backfill aktual:
  ```bash
  python migration/backfill_r2_urls.py --env prod --target r2 --apply
  ```
- [ ] Segera ubah environment variable di Render menjadi `STORAGE_BACKEND=r2` (pastikan seluruh variabel R2 sudah lengkap) dan lakukan deploy.
- [ ] Ulangi `backfill_r2_urls.py --env prod --target r2 --apply` (idempoten) untuk menangkap upload di jeda flip env, lalu pastikan `verify_r2_readiness.py` melaporkan `STILL_SUPABASE=0`.
- [ ] Lakukan smoke test di produksi: upload PDF baru, preview PDF (Bab I–IV & bahan baku), hapus file (termasuk Monitoring Efek Samping), unduh gabungan PDF Bab II, dan buka tautan publik `/dip/{slug}`.

### Tahap D — Mengosongkan Bucket Supabase (Melegakan Kuota)
- [ ] Pantau log produksi selama **6 hari kerja** (Senin–Sabtu, Sabtu ½ hari) setelah cutover untuk memastikan tidak ada error storage maupun `storage_repair`.
- [ ] Jika bersih dan `STILL_SUPABASE=0`, kosongkan **isi objek** di bucket Supabase secara bertahap (dimulai dari 14 file orphan pada hasil audit, lalu objek lama lainnya) dengan otorisasi per batch.
- [ ] **Jangan hapus definisi bucket-nya sendiri** di Supabase dalam rencana ini.

## 5. Prosedur Rollback Singkat

Jika ditemukan kendala akses di produksi setelah cutover (selama isi bucket Supabase belum dihapus):
1. Kembalikan environment variable di Render menjadi `STORAGE_BACKEND=dual` dan deploy ulang.
2. Kembalikan prefix URL di database ke Supabase:
   ```bash
   python migration/backfill_r2_urls.py --env prod --target supabase --apply
   ```
3. Sinkronkan objek baru yang sempat terunggah hanya ke R2 selama jeda cutover kembali ke Supabase via `rclone copy`.
