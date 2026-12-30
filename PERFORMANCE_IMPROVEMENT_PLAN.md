# Roadmap Improvement Performa dan Memori DIP Automation System

**Status:** Rencana / belum diimplementasikan  
**Tanggal:** 30 Desember 2026  
**Baseline referensi:** main `5f56b6a` (PR #148), Python 3.15.3, FastAPI, Supabase.  
**Target lingkungan pembanding:** satu web process dengan batas container 512 MiB.

## 1. Tujuan dan prinsip

- Mengetahui pola penggunaan RAM sebelum mengubah perilaku aplikasi.
- Mengurangi risiko out-of-memory (OOM), duplikasi request, serta alokasi besar yang berjalan bersamaan.
- Mengukur efek setiap improvement secara terpisah, bukan menggabungkan beberapa perubahan sehingga kontribusinya tidak diketahui.
- Menjaga hasil dokumen, formula, keamanan, akses pengguna, dan konsistensi data yang saat ini sudah berjalan.
- Mulai dari perubahan yang kecil dan reversible. Tidak ada kewajiban mengerjakan fase lanjutan apabila data menunjukkan tidak diperlukan.

### Dasar investigasi

OOM dilaporkan pada web service. Audit sumber kode menunjukkan beberapa kandidat yang *perlu dibuktikan*:

- burst GET varian saat membuka edit produk, termasuk permintaan yang berjalan bersamaan;
- pembacaan master bahan baku/batch beserta relasi dan serialisasi data ke template;
- pembacaan beberapa PDF upload ke memori, serta pembuatan PDF, ZIP, dan XLSX;
- potensi retensi resource pada Supabase client sementara dan cache session-expired tanpa batas;
- submit formulir berulang saat operasi masih berlangsung.

Hubungan waktu antara aktivitas aplikasi dan OOM **bukan bukti bahwa route tertentu adalah penyebab akhir**. Alokasi terakhir dapat tidak tercatat apabila proses dihentikan; grafik metrik dengan interval lebar bisa melewatkan peak. RSS yang tidak langsung turun juga belum membuktikan memory leak (allocator dan library native dapat menahan memori). Peningkatan concurrency dari offload handler pada PR #148 adalah hipotesis untuk diuji, bukan alasan untuk me-revert seluruh perubahan.

## 2. Urutan pekerjaan

| No. | Fase | Improvement | Effort relatif | Hasil yang diharapkan |
|---|---|---|---|---|
| 1 | P1 | Observability ringan dan baseline | Kecil | Penggunaan RAM sebelum/sesudah perubahan dapat dibandingkan |
| 2 | P1 | Lock Save saat submit | Kecil | Mencegah request submit ganda dari UI |
| 3 | P1 | Lifecycle Supabase client sementara | Kecil | Mencegah retensi session/timer/thread yang tidak dibutuhkan |
| 4 | P1 | Cache session-expired yang terbatas | Kecil | Ukuran memori cache tetap terkendali |
| 5 | P2 | Lazy-load varian, deduplikasi in-flight, batasi concurrency | Kecil–sedang | Mengurangi burst request dan alokasi bersamaan |
| 6 | P2 | Validasi/upload PDF batch secara bertahap | Sedang | Mengurangi peak RAM dari buffer upload |
| 7 | P3 | Backend pagination dan lazy detail bahan baku/batch | Sedang–besar | Konsumsi RAM halaman tidak tumbuh sebanding seluruh dataset |
| 8 | P3 | Pipeline ZIP/PDF/XLSX hemat memori | Besar | Menekan peak RAM operasi dokumen |
| 9 | P4 | Worker/antrean pekerjaan dokumen (opsional) | Besar | Mengisolasi workload berat dari web service |

Semua item masih backlog; urutan dapat disesuaikan berdasarkan baseline dengan persetujuan pemilik repo. No. 1 harus selesai dan menghasilkan baseline yang dapat direproduksi sebelum no. 2–4 dikerjakan.

## 3. P1 — Pengukuran dan perubahan ringan

### 1. Observability dan baseline (prioritas pertama)

**Usulan branch:** `perf/memory-observability`

- [ ] Rekam baseline kode sekarang tanpa perubahan menggunakan metrik platform (RAM/limit, CPU, restart/OOM, aktivitas request bila tersedia), lalu jalankan workload terkontrol di staging.
- [ ] Tambahkan pengukuran RSS proses, penggunaan/limit memori container (jika tersedia), jumlah thread, request aktif dan durasi request. RSS tidak sama dengan penggunaan total container; jangan menjumlahkan delta request yang overlap atau menganggapnya alokasi route yang pasti.
- [ ] Pengukuran production harus ringan: sampler periodik (usulan awal 30–60 detik), dan event ringkas start/end/error untuk route yang dicurigai; gunakan sampling/rate limit dan batas kardinalitas. Catat request ID acak, nama/pola route kanonis, method, status, durasi, jumlah request aktif dan RSS, tanpa URL mentah, query string, header auth, payload, file, username, email, atau data bisnis.
- [ ] Mulai dari edit produk, API varian, halaman bahan baku, save/edit batch, export Qual-Quan, preview/generate PDF, dan ZIP. Event start/error berguna ketika request tidak pernah berhasil menyelesaikan event end.
- [ ] Gunakan pengumpulan log platform; jangan menambah INSERT ke Supabase setiap request, cache metrik tanpa batas, request jaringan sinkron ke layanan monitoring, atau endpoint debug publik. Collector eksternal dapat menarik metrik platform secara terjadwal dengan credential terbatas di luar aplikasi; tidak ada provider baru yang wajib.
- [ ] Pengukuran harus fail-open terhadap request bisnis, memiliki flag konfigurasi dan dapat dimatikan. Batasi volume dan masa retensi log; jangan log secret. Profiling mendalam (tracemalloc, heap/native profiling, sampler frekuensi tinggi) hanya di staging/lokal, aktif sementara dan berjangka.
- [ ] Bandingkan observability OFF dan ON dalam workload identik. Usulan anggaran awal: kenaikan p95 latency <= 5% serta kenaikan peak memory <= 10 MiB pada run representatif; jika noise tidak memungkinkan kesimpulan, ulangi dan evaluasi sebelum rollout. Tidak ada target yang dinyatakan lulus tanpa data.
- [ ] Setelah review, CI dan QA staging, ajukan rollout instrumentasi ringan secara terpisah untuk memperoleh baseline workload nyata; produksi hanya atas persetujuan eksplisit. Tidak menjalankan load test atau menulis fixture di produksi.

**DoD:** metrik/log dapat dikorelasikan, tidak memuat informasi pengguna/rahasia, error pada sampler tidak menghambat aplikasi, tidak ada pertumbuhan buffer monitoring, overhead terukur, dan tabel baseline B0 serta B1 di bagian 7 terisi. Jangan mulai no. 2 sebelum baseline ini direkam.

### 2. Cegah double-submit Save

**Usulan branch:** `fix/prevent-double-submit`  
**Area:** `app/templates/edit_product.html`, lalu form lain hanya jika audit menunjukkan belum ada guard.

- [ ] Pasang guard saat submit yang berlaku untuk klik cepat dan Enter. Jalankan validasi form/file dahulu; setelah valid, kunci tombol submit, berikan feedback “Sedang menyimpan…” dan status aksesibilitas.
- [ ] Jangan menonaktifkan field yang dibutuhkan server atau mengubah payload, validasi, kontrak redirect, CSRF maupun audit.
- [ ] Reset guard bila validasi gagal, submission dibatalkan/gagal bila tetap berada di halaman, dan saat kembali via BFCache/pageshow. Jalur submit yang sukses tetap terkunci sampai navigasi.
- [ ] Uji klik ganda, Enter berulang, form invalid, retry dan navigasi kembali. Verifikasi satu POST/commit data untuk satu aksi serta payload/redirect yang identik dengan baseline. Guard UI preventif, bukan jaminan idempotensi backend.

**DoD:** tidak ada regresi simpan; request ganda dari UI tertahan; snapshot B2 terisi. Strategi idempotensi server (scope actor/tenant/operasi dan key, payload hash, lifecycle retry) baru dirancang jika diperlukan; bukan bagian perubahan ini.

### 3. Lifecycle client Supabase sementara

**Usulan branch:** `fix/disposable-supabase-client`  
**Area:** `app/main.py` (login), `app/profile_routes.py` (verifikasi password), `app/staging_guard.py`; gunakan pola yang sudah ada di `app/activate_routes.py` sebagai referensi.

- [ ] Audit lifecycle client disposable dengan versi SDK yang dipin; bedakan client global dengan verifier yang dibuat per operasi.
- [ ] Bila hanya digunakan untuk satu verifikasi/auth, nonaktifkan auto-refresh dan persistence session pada client sementara, pastikan resource HTTP/timer yang dimiliki dilepas melalui API SDK yang didukung termasuk jalur exception. Jangan mengubah perilaku shared client, logout pengguna, cookie, refresh browser, atau tenant guard.
- [ ] Uji login sukses/gagal, rate-limit, profile missing/inactive, perubahan password dan retry; cek thread count/RSS sebelum, sesudah beberapa pengulangan, dan setelah idle. Gunakan fixture/mock auth untuk pengulangan terkontrol; jangan menabrak rate limit nyata atau menyentuh akun produksi.

**DoD:** auth tetap benar, tidak ada timer/resource disposable yang terus menumpuk pada uji berulang, B3 terisi; tidak mengklaim ini root cause tanpa bukti.

### 4. Batasi cache session-expired

**Usulan branch:** `fix/bound-session-expired-cache`  
**Area:** `app/main.py` (`_session_expired_last`).

- [ ] Pertahankan fungsi throttle log session-expired, tetapi gunakan TTL dengan penghapusan entry kedaluwarsa dan max size eksplisit; kebijakan eviksi deterministik dan aman terhadap concurrency.
- [ ] Hindari cardinality tanpa batas dari path/raw input atau identifier tidak tepercaya. Gunakan label route yang terkontrol; bila perlu membedakan sesi, gunakan identifier non-PII yang terkontrol dan jangan menuliskannya ke log publik.
- [ ] Uji TTL, max capacity, key berulang, request paralel dan tidak adanya perubahan status auth/redirect/rate limit.

**DoD:** batas cache dibuktikan dengan input unik berulang, throttle log dan auth tetap benar, B4 terisi. Ukur dampak memori; perbaikan preventif tetap mungkin berguna walaupun delta RAM kecil.

## 4. P2 — Kurangi peak dari operasi yang sering bercampur

### 5. Lazy-load varian dan kendalikan concurrency

**Usulan branch:** `perf/variants-request-budget`  
**Area:** `app/templates/edit_product.html`, `app/products_routes.py`, `app/raw_materials_routes.py`, `app/offload.py` bila perlu.

- [ ] Inventaris kebutuhan data varian saat render vs saat pengguna membuka/mengubah bahan; manfaatkan data server-rendered yang sudah valid. Jangan menghilangkan varian terpilih atau menyebabkan formula legacy/komposit berubah.
- [ ] Dedup berdasarkan raw material ID dan share in-flight promise dalam lingkup halaman; batch/queue dengan concurrency terbatas berdasarkan baseline. Invalidasi cache ketika varian berubah; kegagalan request tidak boleh mengunci retry. Tangani respons yang datang tidak berurutan.
- [ ] Bila pembatasan backend diperlukan, gunakan limiter terukur khusus workload berat; pastikan tidak menahan lock saat operasi I/O yang tidak perlu serta tidak memblokir event loop atau mengubah kontrak handler.
- [ ] Ukur jumlah GET, peak RAM, durasi edit/render, error dan antrean; uji formula dengan bahan berulang, varian lama/default, bahan tanpa varian, ubah pilihan cepat dan error jaringan. Pertahankan ID variant, Decimal dan aturan pemilihan komponen.

**DoD:** burst dan peak memory berkurang pada fixture yang ekuivalen, UI/formula tetap benar. B5 terisi.

### 6. Upload PDF batch secara bertahap

**Usulan branch:** `perf/batch-pdf-upload-memory`  
**Area:** `app/raw_materials_routes.py`, `app/file_validation.py`, `app/object_store.py`. Teladani upload produk yang sudah menggunakan spool/validasi bertahap.

- [ ] Validasi semua file (CoA/halal/QC) menggunakan pembacaan bounded chunk/spooled file. Jangan mempertahankan seluruh bytes beberapa PDF sekaligus. Rewind dengan benar sebelum upload; upload satu per satu atau concurrency terukur.
- [ ] Pertahankan limit, magic bytes, nama/metadata, backend supabase/dual/r2, semantik replace/delete, audit, serta konsistensi record dan object storage. Jangan mulai write jika validasi input gagal. Bersihkan resource/file temporary pada jalur gagal dan cancel; lakukan kompensasi/cleanup objek yatim sesuai kontrak yang ada.
- [ ] Uji batch tanpa file, satu file, tiga PDF valid sintetis mendekati batas ukuran, PDF invalid/kosong/oversize, failure storage di tengah proses, retry dan replace. Verifikasi file yang tersimpan dan dapat dibaca sama dengan fixture, tanpa mengubah file/dokumen lain.

**DoD:** peak lebih rendah dibanding baseline upload, dokumen/DB/audit konsisten, tidak ada file temporary tersisa setelah selesai/error, B6 terisi.

## 5. P3 — Skalabilitas dataset dan pipeline dokumen

### 7. Backend pagination dan lazy detail

**Usulan branch:** `perf/raw-materials-pagination`  
**Area:** `app/raw_materials_routes.py`, `app/templates/raw_materials.html`.

- [ ] Ukur biaya query, serialisasi nested data dan render, bukan hanya berat HTML browser. Pagination di server (awal 25–50 item, parameter dibatasi), select kolom minimum untuk daftar; hindari full dataset tersimpan lagi sebagai JSON tombol/global state.
- [ ] Lazy-load detail modal, batch, komponen/varian dan dokumen saat diperlukan; batasi ukuran respons. Pencarian/pengurutan/filter dijalankan sebelum pagination dengan order stabil (tie-breaker unik). Gunakan query agregasi atau RPC bila terukur perlu; perubahan skema/RPC membutuhkan rencana migrasi terpisah.
- [ ] Usage count = produk unik, ED, summary status, dan pencarian harus akurat pada seluruh cakupan data yang diizinkan, bukan hanya halaman saat ini. Pertahankan company/tenant, row access, pemilihan batch terbaru dan kesimpulan, filter dokumen, dan data legacy.
- [ ] Uji navigasi antarhalaman, filter lintas halaman, halaman kosong, sort stabil, penambahan/edit/hapus dengan page aktif, modal dan akses admin/non-admin. Bandingkan dataset sintetis ukuran saat ini dan pertumbuhan 2x/5x; catat ukuran JSON/HTML, query, latency, dan peak RAM.

**DoD:** halaman tidak memuat detail keseluruhan master secara default; hasil filter/agregasi dan fungsi modal sama; memori saat dataset tumbuh terkendali. B7 terisi.

### 8. Pipeline ZIP/PDF/XLSX

**Usulan branch:** `perf/document-generation-memory`; pecah per generator bila perlu.  
**Area:** `app/dip_documents.py`, `app/safe_fetch.py`, pipeline PDF Bab I–IV dan export Excel.

- [ ] Prioritas ZIP Bab II: ganti buffer ZIP penuh dengan temporary/spooled file yang lifecycle-nya mengikuti response; proses satu dokumen secara bertahap. Jangan memakai disk persisten yang diasumsikan tersedia; verifikasi kapasitas disk temporary dan cleanup termasuk client disconnect/cancel.
- [ ] Audit buffer fetch (chunks/join), PdfReader/PdfWriter dan openpyxl; batasi agregat bytes, concurrency, dan resource tanpa mengubah file output atau kontrak. Pertahankan allowlist/SSRF guard, timeout, limit byte dan tidak mengakses URL dari DB secara langsung.
- [ ] Optimasi ZIP bahan/admin, preview dan ekspor lain hanya jika profiling mengidentifikasi manfaat. Hindari asumsi streaming HTTP berarti generator tidak lagi menahan seluruh dokumen.
- [ ] Uji nama/order file ZIP, keberadaan dokumen wajib dan PERHATIAN bila berlaku, page count/teks/marker PDF, formula/kolom/styles XLSX, multi-company, kegagalan fetch, retry dan cleanup. Bandingkan isi secara semantik (byte-identik jika output memang deterministik) dengan fixture baseline. Test download selesai dan disconnect.

**DoD:** tidak ada regresi artefak; penurunan peak terbukti, disk/temp files terkontrol, B8 terisi.

## 6. P4 — Worker/antrean (opsional, bukan komitmen)

### 9. Pisahkan workload berat

Hanya lanjut jika P1–P3 masih menunjukkan bahwa pekerjaan dokumen berat menyebabkan peak atau antrean tidak dapat ditangani aman di web service.

- [ ] Buat ADR ringkas: alternatif limiter sederhana, worker terpisah, biaya/kapasitas instance, queue persisten, storage output dan TTL. Hindari worker tambahan jika total resource/cost tidak sebanding manfaat.
- [ ] Jika disetujui: job ID idempotent, status/progress, retry/backoff/timeout, batas queue dan concurrency, ownership/tenant check, otorisasi unduh, retention/cleanup, safe fetch, serta failure/cancel/recovery. Web service tidak memegang hasil besar; pertahankan alur UI yang jelas.
- [ ] Uji isolasi, job overlap, retry tanpa duplikasi, restart worker, error storage, job tidak sah, pembersihan dan kompatibilitas UX. Ukur RAM total seluruh service, waktu selesai dan biaya; jangan menyebut RAM web turun apabila total beban justru memburuk tanpa mengukur.

**DoD:** keputusan go/no-go terdokumentasi; jika dibangun, B9 terisi dan pengguna menyetujui konsekuensi infrastruktur. Default: tidak dijalankan.

## 7. Protokol baseline dan benchmark

### Workload terkontrol (staging saja)

- Gunakan commit baseline yang dipin, versi Python/dependency/start command/warmup yang sama, satu process, container 512 MiB, dataset sintetis identik dan backend storage staging terisolasi. Di Windows/lokal tanpa cgroup, lakukan reproduksi setara Linux container untuk hasil limit yang comparable; jangan memakai env produksi. Ikuti launcher dan guard `AGENTS.md`, termasuk pemisahan bucket `-stg`.
- Rekam cold start, warm idle (mis. 5 menit), single operation, operasi berulang dan idle sesudahnya (mis. 5 menit). Lakukan pengulangan terukur (minimal tiga run untuk benchmark yang relevan), bukan mengulang E2E penuh tanpa alasan. Reset container/fixture untuk perbandingan cold/warm yang sama. Catat interval sampling, konfigurasi concurrency, ukuran file/dataset, versi, timestamp dan variabilitas.
- Workload A: login/verifikasi disposable lewat fixture/mock yang terkendali dan cache session-expired.
- B: buka edit produk dengan banyak formula/baris berulang; simpan, buka kembali, ubah varian; double-submit Save melalui UI; hitung request varian dan POST.
- C: buka daftar bahan baku/batch berulang, cari/filter/detail, tambah batch dengan dan tanpa file sintetis.
- D: preview/generate Bab I–IV, ZIP Bab II & ZIP dokumen bahan baku, export Qual-Quan (uji satu per satu).
- E: overlap B/C/D pada concurrency bertahap yang realistis setelah single-operation lulus. Hentikan load jika pemakaian mendekati limit (mis. >= 90% selama 5 sampel berurutan atau lebih cepat bila tren naik tajam/error); catat peak dan apakah testing terhenti. Jangan sengaja menyebabkan restart produksi.
- Untuk debugging di staging, gunakan interval sampel cukup rapat untuk peak (mis. 0.25–1 detik sementara) dan cgroup peak bila tersedia; profiling/tracemalloc hanya sesi khusus karena mengubah overhead. Jangan membandingkan run dengan profiler ON vs OFF sebagai efek optimasi.

### Metrik wajib dan format pencatatan

RSS (MiB), memory container/limit dan peak (MiB), thread count, request aktif maksimum, jumlah request per operasi, p50/p95 latency, error/status, restart/OOM, ukuran artefak/HTML/payload untuk skenario relevan. Catat cold, warm, peak, post-idle; delta peak terhadap run pembanding dan baseline B1. Bila tidak terukur, tulis N/A beserta alasan; jangan isi angka nol fiktif.

| Snapshot | Perubahan | Commit / workload / run | Warm RSS | Peak container | Post-idle RSS | Threads / req aktif | p95 / error / OOM | Delta peak vs sebelumnya / B1 |
|---|---|---|---|---|---|---|---|---|
| B0 | Before observability (OFF) | — | — | — | — | — | — | — |
| B1 | Observability ON (baseline resmi sebelum optimasi) | — | — | — | — | — | — | — |
| B2 | Save lock | — | — | — | — | — | — | — |
| B3 | Client lifecycle | — | — | — | — | — | — | — |
| B4 | Bounded cache | — | — | — | — | — | — | — |
| B5 | Variants | — | — | — | — | — | — | — |
| B6 | PDF batch upload | — | — | — | — | — | — | — |
| B7 | Pagination | — | — | — | — | — | — | — |
| B8 | Dokumen | — | — | — | — | — | — | — |
| B9 | Worker (jika diperlukan) | — | — | — | — | — | — | — |

Buat tabel per workload (jangan mencampur dataset/operasi yang berbeda). Delta = peak sesudah minus peak sebelum; negatif berarti lebih hemat. B0 vs B1 mengukur overhead observability; optimasi dibandingkan dengan B1 dan snapshot sebelumnya, semua dengan konfigurasi pengukuran sama. Untuk perubahan preventif, metrik keberhasilan utama dapat berupa request duplikat/thread/cache, bukan target penurunan RAM yang dipaksakan.

### Gate tiap PR implementasi

- [ ] Baseline dan hasil sesudah tersedia untuk skenario terdampak, termasuk batas sampling; bila tidak comparable, tandai inconclusive.
- [ ] Static checks, pure-local regression, CI quality matrix serta satu putaran E2E staging yang relevan melalui entry point resmi; dokumentasikan command, hasil aktual, dan bagian yang belum diuji. Bukan klaim semua E2E lulus jika hanya subset yang dijalankan.
- [ ] Tidak ada regresi akses, formula, dokumen, audit, redirect, status, keamanan CSRF/SSRF, tenant, atau storage. Test fixture dibersihkan.
- [ ] Target operasional awal: tidak ada OOM pada workload representatif yang diuji, peak container idealnya <= 80% limit (sekitar 410 MiB), p95 latency tidak memburuk secara material. Ini target headroom, bukan jaminan produksi. Bila peak masih tinggi, ukur penyebab berikutnya dan catat keputusan.
- [ ] Satu PR per improvement (atau pecah sub-PR), review bukti sebelum lanjut. Jika regresi, perbaiki atau revert perubahan terkait saja. Tidak membatalkan migrasi atau PR #148 secara menyeluruh tanpa bukti dan rencana yang disetujui.

## 8. Rollout, keamanan, dan batas pekerjaan

- PR planning ini hanya dokumentasi. Tidak menjalankan aplikasi, membuat/mengubah resource, mengubah konfigurasi Render/Supabase, migrasi, merge, deploy, atau mengaktifkan kembali staging.
- Implementasi, staging yang membutuhkan provisioning, rollout production dan setiap migrasi mengikuti `AGENTS.md`; minta persetujuan eksplisit pemilik repo untuk tindakan yang menyentuh produksi. Jangan melakukan stress test di produksi.
- Sesudah rollout yang disetujui, amati RAM/limit, jumlah restart dan error pada penggunaan normal. Usulan alert: OOM baru atau >90% selama lima sampel satu menit berturut-turut. Alert bukan aksi restart otomatis. Bandingkan workload setara; traffic production bervariasi sehingga korelasi bukan eksperimen terkontrol.
- Rollback instrumentasi lewat flag dan rollout kode lewat prosedur release yang disetujui; verifikasi kompatibilitas skema sebelum rollback code. Upgrade kapasitas Render dapat menjadi mitigasi terpisah bila gangguan berulang, dengan biaya dan persetujuan pemilik repo; bukan pengganti investigasi.
- Repo publik: hanya hasil sintetis atau agregat non-sensitif yang boleh didokumentasikan. Jangan commit data pengguna/bisnis, catatan aktivitas produksi, dump, identifier proyek/account internal, raw logs, signed URL, credential, env, atau file klien.

## 9. Checklist progres

- [ ] P1.1 — Observability & baseline B0/B1
- [ ] P1.2 — Save lock & B2
- [ ] P1.3 — Client lifecycle & B3
- [ ] P1.4 — Cache bound & B4
- [ ] Review hasil P1 dan tentukan scope P2
- [ ] P2.5 — Varian & B5
- [ ] P2.6 — Upload & B6
- [ ] Review hasil P2 dan tentukan scope P3
- [ ] P3.7 — Pagination & B7
- [ ] P3.8 — Dokumen & B8
- [ ] Keputusan go/no-go P4.9 berdasarkan hasil pengukuran dan biaya
