# Roadmap Improvement Performa dan Memori DIP Automation System

**Status:** 1A dan 1B telah digabung melalui PR #150. No. 2 telah digabung melalui PR #152. No. 3 telah digabung melalui PR #153. No. 4 diimplementasikan lokal.
**Revisi:** 30 Desember 2026, setelah review PR #149  
**Referensi kode:** main `5f56b6a` (PR #148), Python 3.15.3, FastAPI, Supabase.  
**Target pembanding:** satu web process, batas container 512 MiB.

## 1. Tujuan dan dasar investigasi

- Mengetahui penggunaan RAM sebelum optimasi, mengurangi OOM, dan mempertahankan responsivitas serta kebenaran data.
- Utamakan observability ringan dan pembatasan concurrency yang bisa dibalik. **Jangan menahan fix kecil hanya karena staging atau benchmark formal belum tersedia.**
- Pisahkan PR/rollout bila praktis agar efek masing-masing perubahan dapat dibedakan; jangan me-revert PR #148 atau migrasinya tanpa bukti.

PR #148 mengubah sejumlah handler sinkron dari eksekusi blocking di event loop menjadi `run_in_threadpool` di `app/offload.py`. Ini meningkatkan responsivitas, tetapi memungkinkan lebih banyak pekerjaan blocking berjalan bersamaan. Default AnyIO documented adalah 40 token per event loop; app belum menetapkan limiter eksplisit untuk jalur tersebut. Ini membuat concurrency hipotesis prioritas tinggi, **bukan bukti root cause**. Sebagian route async/blocking lama dan pekerjaan di luar AnyIO tidak ikut limiter. Khusus ZIP Bab II, fetch PDF paralel via `httpx.AsyncClient` + `asyncio.gather` (hingga lima dokumen per bahan), render `pisa.CreatePDF`, penulisan ZIP dan buffer `BytesIO` berjalan di route async tanpa offload bagian tersebut; cap token tidak membatasi alokasi PDF/ZIP itu. Auth dependency tetap dapat menggunakan pool.

Pada jendela event yang diperiksa sebelum rollout #148 (1–23 Desember 2026), tidak ditemukan event kegagalan/OOM; ada restart manual. Ini bukan bukti tidak pernah OOM di luar jendela tersebut. Korelasikan event dengan request timing, memory usage serta restart. Pengamatan kejadian sebelum/sesudah rollout dan burst request tidak membuktikan sebab; grafik interval satu menit bisa melewatkan spike. RSS yang tidak segera turun juga bukan bukti memory leak. Workload tersangka lain: prefetch banyak varian saat edit produk, buffer upload/generate dokumen, serialisasi master bahan baku, dan resource disposable/cache tanpa batas.

## 2. Urutan pekerjaan

| No. | Fase | Improvement | Effort | Tujuan |
|---|---|---|---|---|
| 1A | P1 | Logging RAM ringan dan baseline praktis | Kecil | Melihat tren dan mengaitkan aktivitas endpoint |
| 1B | P1 | Batasi token threadpool AnyIO (eksperimen prioritas) | Kecil | Mengurangi alokasi yang overlap, tanpa revert #148 |
| 2 | P1 | Lifecycle Supabase client sementara | Kecil | Mencegah timer/session yang tak diperlukan |
| 3 | P1 | Lock Save saat submit | Kecil | Mengurangi submit ganda dari UI |
| 4 | P1 | Batas cache session-expired | Kecil | Mencegah pertumbuhan entry tanpa batas |
| 5 | P2 | Lazy-load varian + dedup request | Kecil–sedang | Mengurangi burst di sumbernya |
| 6 | P2 | Upload PDF batch secara bertahap | Sedang | Menurunkan peak buffer file |
| 7 | P3 | Backend pagination + lazy detail | Sedang–besar | Skalabilitas bahan baku/batch |
| 8 | P3 | Pipeline ZIP/PDF/XLSX hemat memori | Besar | Menurunkan peak dokumen |
| 9 | P4 | Worker/antrean dokumen (opsional) | Besar | Isolasi workload apabila diperlukan |

**Eksekusi praktis:** logging (1A) → limiter (1B) → client login (2) → Save lock/cache (3–4). Jika limiter belum cukup, percepat no. 5 setelah menguji pola request. No. 1A dan 1B sebaiknya deploy terpisah jika memungkinkan agar delta dapat diamati; jika mendesak dan disetujui untuk satu rollout, catat kombinasi dan jangan mengatribusikan hasil ke salah satu bagian secara pasti.

## 3. P1 — Observability dan mitigasi ringan

### Catatan implementasi dan baseline 1A–1B

- Render produksi, commit `5f56b6a`, 29 Des 06.30 sampai 30 Des 06.30 UTC 2026. Maksimum teramati 506,7 MiB dari 512 MiB pada 02.45 UTC (interval 5 menit). Events mencatat dua OOM pada 02.48 dan 04.48 UTC, masing-masing kembali tersedia sekitar 18 detik kemudian. Durasi maksimum dalam sampel log timing 02.43–02.49 (10 baris) dan 04.43–04.49 (100 baris terakhir) masing-masing 943 dan 1779 ms. Request yang terputus sebelum END bisa luput. Penyebab belum diketahui.
- Aktifkan 1A dengan `DIP_MEMORY_LOG=1` saat startup. Default mati. Sampel stdout langsung lalu setiap 30 detik mengukur proses. Untuk limit dan penggunaan container tetap gunakan Render. START hanya untuk kelompok path terpilih, END menyertakan ID yang sama. `REQUEST_TIMING_LOG=0` menonaktifkan keduanya tanpa mematikan sampler atau Server-Timing.
- Uji 1B terpisah dengan `DIP_THREADPOOL_TOKENS=6`. Hapus variabel lalu restart untuk kembali ke default. Nilai kosong atau selain integer positif menggagalkan startup. Perhatikan antrean auth dan latency bersama RSS.
- Smoke ASGI lokal Python 3.12, warmup dimock, 9 GET varian simulasi (blocking 150 ms) disusul health asli dan GET dokumen simulasi. Default 40 memberi 9 slot terpakai dan 0 antre, cap 6 memberi 6 terpakai dan 3 antre. Semua 200, health <3 ms, dokumen 156 vs 273 ms. Ini satu putaran sintetis tanpa DB dan render dokumen. Belum membuktikan penghematan RAM. Pertahankan default sampai rollout eksperimen disetujui dan alur riil diukur.

### 1A. Logging RAM ringan dan baseline praktis

**Usulan branch:** `perf/memory-observability`  
**Area:** `app/request_timing.py` dan startup `app/main.py`.

- [ ] Ambil baseline historis dari Render Metrics/Events/request timing yang sudah ada (commit, waktu, RAM/limit, restart). Tidak perlu menunggu staging aktif.
- [x] **MVP 1: satu sampler periodik** (awal 30–60 detik) menulis satu baris ke stdout: timestamp, RSS MiB, jumlah thread, jumlah request aktif, borrowed/total token AnyIO. Baca usage/limit container dari Render, bukan menambah collector eksternal. Counter aktif naik/turun sekali per request termasuk error/cancel; sampler dimulai sekali di startup, berhenti di shutdown. Untuk 1B, `tasks_waiting` kecil dan berguna untuk evaluasi antrean; tambah di tahap limiter bila belum tersedia.
- [x] **MVP 2: tambah event START di `RequestTimingMiddleware`** (existing END di finally tetap dipakai; sertakan ID request acak yang sama di START/END). Utamakan route edit/variants/raw materials/NIES/PDF/ZIP/XLSX, gunakan nama route jika tersedia atau bucket path allowlist yang stabil jika routing belum resolved; tidak mencatat path mentah, query, payload, token, PII atau file. Jangan log start health/static rutin atau tambah volume log tanpa batas.
- [ ] Flag sederhana agar bisa dimatikan, logging/sampler failure tidak memengaruhi request bisnis. Tidak ada DB write/HTTP request dari sampler, buffer metrik, endpoint debug, dashboard baru, atau profiling berat. Test lokal singkat: flag OFF/ON, paired start/end termasuk error, counter kembali nol, sampler hanya sekali, log aman. CI hijau lalu ajukan rollout terpisah setelah persetujuan owner; staging smoke bila tersedia, catat bila tidak.

**DoD MVP:** satu baris metrik per interval dan START/END yang dapat dikorelasikan, overhead rendah, tidak ada informasi sensitif. Baseline historical + sampel produksi sesudah rollout bila memungkinkan. Profiling mendalam, detail cgroup in-app, logging tambahan, dan dashboard eksternal **ditunda** sampai terbukti diperlukan.

### 1B. Mitigasi concurrency threadpool (eksperimen prioritas)

**Usulan branch:** `perf/limit-threadpool-concurrency`  
**Area:** `app/main.py` startup yang sudah memasang access-log filter dan document warmup; `app/offload.py`.

Mulai dengan **6 token** sebagai nilai percobaan, konfigurabel dan reversible. Contoh arah implementasi (bukan kode yang sudah berubah):

```python
from anyio import to_thread

# Di async startup/lifespan, sebelum melayani request:
to_thread.current_default_thread_limiter().total_tokens = 6
```

- [x] Gunakan konfigurasi integer positif terverifikasi, mis. `DIP_THREADPOOL_TOKENS`; bila tidak diset, pertahankan default runtime. Nilai 6 bukan hasil benchmark dan boleh disesuaikan setelah mengukur. Validasi config saat startup, log hanya jumlah token efektif. Jika berganti ke lifespan, jangan hilangkan startup yang sudah ada termasuk warmup, guard, dan quiet/access-token log filter. Pertimbangkan deklarasi AnyIO sebagai dependency langsung yang diuji di matriks repo jika app mengimpornya.
- [ ] Limiter bawaan dipakai bersama oleh Starlette/FastAPI: offload handler, dependency sinkron, operasi file/upload/background sinkron, bukan khusus varian. Di DIP, `get_current_user` memakai `@offload_blocking` sehingga sebagian besar request terautentikasi turut menunggu slot pool. Enam handler lambat dapat membuat auth/navigasi request lain ikut antre. `/health` sendiri adalah route async tanpa dependency auth, jadi tidak menunggu token secara langsung; event loop yang terblokir (misalnya render PDF sync di route async) tetap dapat memperlambatnya. Jangan menyimpulkan kesehatan aplikasi hanya dari health check. Tidak membatasi semua jenis thread atau alokasi async. Jangan menambah limiter per handler yang menyebabkan peminjaman token ganda atau deadlock; jangan menahan lock/koneksi sambil menunggu operasi lain yang membutuhkan pool.
- [ ] Ukur total/borrowed tokens, tasks waiting, active requests, peak RAM, durasi login/navigasi/edit/variants/upload/download dan error/timeout. Gunakan workload lokal atau staging kecil yang terdiri atas beberapa GET varian bersamaan serta operasi dokumen/health. Pastikan max aktivitas blocking dibatasi, request antre selesai, cancel/unhandled error tidak menghabiskan slot, dan operasi ringan tetap responsif; tidak ada uji beban production.
- [ ] Review satu putaran test relevan dan CI; apabila staging off, smoke lokal terisolasi dengan konfigurasi sebanding sedapatnya. Jika hasil layak, ajukan deployment terpisah; amati penggunaan normal, antrean, latency dan OOM. Bandingkan health dan respons halaman terautentikasi saat slot terisi; health yang lancar bukan bukti auth bebas antre. Bandingkan dengan observasi sebelum perubahan. Bila ram lebih rendah namun request timeout/starvation atau respons lambat, naikkan cap bertahap atau revert konfigurasi; jika perlu, rancang limiter spesifik workload berat pada fase berikut.
- [ ] Jangan mengurangi validasi/security, mengubah concurrency kontrak bisnis, menggeser satu operasi menjadi dua write, atau menganggap 6 token menjamin 512 MiB aman. Limiter ini tidak membatasi fetch dan render ZIP Bab II karena jalurnya async; OOM saat download ZIP tidak otomatis menggugurkan hipotesis concurrency. Pisahkan temuan dan prioritaskan pengukuran PDF/ZIP pada no. 8 jika evidence mendukung.

**DoD:** cap efektif dan dapat dikembalikan, antrean/latency terukur, tidak ada regresi alur kritis. Keputusan lanjut/adjust/revert dicatat. Tidak perlu menunggu benchmark penuh P1 untuk memperbaiki client disposable berikutnya.

Referensi teknis: [Starlette thread pool](https://starlette.dev/threadpool/), [AnyIO worker-thread limiter](https://anyio.readthedocs.io/en/stable/threads.html#adjusting-the-default-maximum-worker-thread-count).

### 2. Lifecycle client Supabase sementara (login/password)

**Usulan branch:** `fix/disposable-supabase-client`  
**Area:** `app/staging_guard.py::staging_client`; caller `app/main.py` (login), `app/profile_routes.py` (change password), **`app/admin_users_routes.py` (admin delete user)**. `app/activate_routes.py` sudah memakai opsi disposable.

- [x] Pusatkan opsi di helper `staging_client()`: pertahankan pemeriksaan target dan key, gunakan opsi baru untuk setiap client. Jangan mengubah shared singleton `app.database.supabase`.
- [x] Pada Supabase SDK yang dipin 2.31.0, `SyncClientOptions.replace()` memakai `new_value or self.old_value` untuk kedua flag boolean. Jika nilai sebelumnya `True`, `replace(...=False)` tidak benar-benar mematikannya. Gunakan konstruktor langsung seperti pola activation:

```python
from supabase.lib.client_options import SyncClientOptions

# Setelah guard lolos dan konfigurasi valid:
return create_client(
    url, key,
    options=SyncClientOptions(auto_refresh_token=False, persist_session=False),
)
```

- [x] Verifikasi opsi efektif pada pinned SDK (bukan hanya assert argument mock); disposable sign-in tidak membutuhkan timer auto-refresh/persist session. Login menggunakan access token dari hasil sign-in untuk cookie; tidak ditemukan penyimpanan refresh token di jalur login yang diperiksa. Tidak ada pekerjaan rotasi refresh token dalam scope. Pertahankan hasil sign-in, profile check, greeting, cookies/expiry, status akses akun dan admin action.
- [x] Client sementara dilepas setelah operasi selesai termasuk exception. SDK belum menyediakan public close API untuk keseluruhan client sebagaimana komentar di route password; jangan memanggil API internal, sign-out/revoke user, atau menutup shared HTTP client. Bila memilih explicit owned HTTP client/close, audit ownership dan API yang didukung sebagai perubahan terukur terpisah.
- [x] Uji login email/username sukses dan gagal, profil missing/pending/inactive, pergantian password benar/salah, staging guard fail-closed, dan admin delete melalui mock/fixture lokal terisolasi (jangan hapus akun production). Pastikan client admin tetap memiliki otorisasi yang benar; login tidak menggunakan ulang verifier sebagai service role. Uji timer/thread pada pengulangan disposable bila praktis, bukan load auth sungguhan.

**Verifikasi lokal (Python 3.12, Supabase 2.31.0)** — Sign-in berulang dengan respons HTTP simulasi mengembalikan sesi tanpa memulai timer refresh atau menulis ke storage. Client admin baru memakai otorisasi service role. Tes mencakup login email/username, profil hilang, kedua status belum aktif (`pending` dan `cancelling`), password benar/salah, guard staging dan admin delete simulasi. Referensi lokal dilepas tanpa sign-out. Waktu pelepasan resource SDK bergantung pada garbage collection. Belum diuji di staging.

**DoD:** opsi benar-benar false, caller tetap berjalan, tidak muncul timer yang tidak perlu; catat verifikasi singkat. Perbaikan kecil tidak ditahan hanya karena B1 formal/staging remote belum ada.

Referensi: [SDK Supabase v2.31.0 ClientOptions](https://github.com/supabase/supabase-py/blob/v2.31.0/src/supabase/src/supabase/lib/client_options.py).

### 3. Cegah double-submit Save

**Usulan branch:** `fix/prevent-double-submit`  
**Area:** `app/templates/edit_product.html`.

- [x] Pasang guard submit setelah form/file valid, cegah klik/Enter berulang, kunci tombol saja, tampilkan “Sedang menyimpan…” dan `aria-busy`. Payload, CSRF, validasi, redirect dan audit tetap sama.
- [x] Reset guard jika validasi gagal, retry/cancel yang tetap di halaman, dan navigasi kembali via pageshow/BFCache.
- [x] Uji klik/Enter ganda (satu POST), invalid form/retry, save normal dan halaman kembali.
- [x] Formula Bab II sudah diganti secara atomik oleh RPC `replace_product_formula` (migrasi 010 dan 020); tidak ada asumsi formula tersimpan setengah akibat concurrent submit. Tujuan guard adalah menghindari kerja/write berulang, bukan mengganti transaksi. RPC/semantik formula jangan diubah. Idempotensi backend hanya jika ditemukan kebutuhan terpisah.

**Verifikasi lokal** — `python scripts/verify_product_save.py` dengan Playwright dan Chromium, template edit dirender dengan data simulasi dan seluruh request dicegat. Klik ganda dan Enter ganda masing-masing menghasilkan satu POST. Kolom wajib, formula, file terlalu besar, pembatalan, coba ulang, payload dan navigasi kembali lulus. Jika browser tidak melaporkan pembatalan, opsi buka kunci manual muncul setelah 15 detik dengan konfirmasi. Periksa hasil di tab lain sebelum mencoba lagi karena server bisa tetap memproses POST sebelumnya.

**DoD:** satu aksi UI menghasilkan satu submit; simpan valid tidak regresi. Tidak perlu membuktikan penghematan RAM besar untuk perubahan preventif.

### 4. Batasi cache session-expired

**Usulan branch:** `fix/bound-session-expired-cache`  
**Area:** `app/main.py::_session_expired_last`.

- [x] Pertahankan throttle log, tambahkan TTL dengan eviksi entry kedaluwarsa dan max size deterministik (aman terhadap concurrency). Hindari label dari path mentah atau identifier tidak tepercaya; gunakan pola route yang terkontrol dan identifier non-PII bila perlu membedakan sesi.
- [x] Unit test TTL, cap dengan input unik berulang, key yang sama, eviction dan concurrency. Jangan ubah status auth/redirect/rate limit.
- [x] Dokumentasikan bound dan ukur pertumbuhan cache/threads/RSS bila relevan.

**Implementasi** — Maksimal 256 entri per proses. Satu log 401 per pola route FastAPI untuk semua sesi selama 300 detik sejak log pertama. Route yang tidak dikenali memakai satu label `unmatched`. Cache dan log ini tidak memuat email, JWT atau path mentah. Pada 401 berikutnya, entri kedaluwarsa dibuang berdasarkan waktu monotonik. Jika penuh, entri tertua dikeluarkan lebih dulu dan bisa dicatat lagi sebelum 300 detik. Lock hanya melindungi operasi cache.

**Verifikasi lokal** — Python 3.12, 100.000 kunci sintetis unik. Pada 10.000 dan 100.000 kunci, cache tetap 256 entri, satu thread, RSS proses 65,59 MiB (awal 65,52 MiB). Ini pengukuran satu proses lokal, bukan estimasi penghematan produksi. Uji terpisah dengan 12 thread untuk kunci sama hanya mengizinkan satu log. Redirect 303 ke `/login?warning=session_expired` tetap berlaku.

**DoD:** cache tetap bounded dan perilaku session expired benar. Tidak perlu benchmark penuh sebagai gate untuk fix preventif.

## 4. P2 — Kurangi peak dari operasi yang sering bercampur

### 5. Lazy-load varian dan kendalikan concurrency

**Usulan branch:** `perf/variants-request-budget`  
**Area:** `app/templates/edit_product.html`, `app/products_routes.py`, `app/raw_materials_routes.py`, `app/offload.py` bila perlu.

- [ ] Inventaris kebutuhan data varian saat render vs saat pengguna membuka/mengubah bahan; manfaatkan data server-rendered yang sudah valid. Jangan menghilangkan varian terpilih atau menyebabkan formula legacy/komposit berubah.
- [ ] Dedup berdasarkan raw material ID dan share in-flight promise dalam lingkup halaman; batch/queue dengan concurrency terbatas berdasarkan baseline. Invalidasi cache ketika varian berubah; kegagalan request tidak boleh mengunci retry. Tangani respons yang datang tidak berurutan.
- [ ] Bila pembatasan backend diperlukan, gunakan limiter terukur khusus workload berat; pastikan tidak menahan lock saat operasi I/O yang tidak perlu serta tidak memblokir event loop atau mengubah kontrak handler.
- [ ] Ukur jumlah GET, peak RAM, durasi edit/render, error dan antrean; uji formula dengan bahan berulang, varian lama/default, bahan tanpa varian, ubah pilihan cepat dan error jaringan. Pertahankan ID variant, Decimal dan aturan pemilihan komponen.

**DoD:** burst dan peak memory berkurang pada fixture yang ekuivalen, UI/formula tetap benar. hasil pengukuran singkat dicatat.

### 6. Upload PDF batch secara bertahap

**Usulan branch:** `perf/batch-pdf-upload-memory`  
**Area:** `app/raw_materials_routes.py`, `app/file_validation.py`, `app/object_store.py`. Teladani upload produk yang sudah menggunakan spool/validasi bertahap.

- [ ] Validasi semua file (CoA/halal/QC) menggunakan pembacaan bounded chunk/spooled file. Jangan mempertahankan seluruh bytes beberapa PDF sekaligus. Rewind dengan benar sebelum upload; upload satu per satu atau concurrency terukur.
- [ ] Pertahankan limit, magic bytes, nama/metadata, backend supabase/dual/r2, semantik replace/delete, audit, serta konsistensi record dan object storage. Jangan mulai write jika validasi input gagal. Bersihkan resource/file temporary pada jalur gagal dan cancel; lakukan kompensasi/cleanup objek yatim sesuai kontrak yang ada.
- [ ] Uji batch tanpa file, satu file, tiga PDF valid sintetis mendekati batas ukuran, PDF invalid/kosong/oversize, failure storage di tengah proses, retry dan replace. Verifikasi file yang tersimpan dan dapat dibaca sama dengan fixture, tanpa mengubah file/dokumen lain.

**DoD:** peak lebih rendah dibanding baseline upload, dokumen/DB/audit konsisten, tidak ada file temporary tersisa setelah selesai/error, hasil pengukuran singkat dicatat.

## 5. P3 — Skalabilitas dataset dan pipeline dokumen

### 7. Backend pagination dan lazy detail

**Usulan branch:** `perf/raw-materials-pagination`  
**Area:** `app/raw_materials_routes.py`, `app/templates/raw_materials.html`.

- [ ] Ukur biaya query, serialisasi nested data dan render, bukan hanya berat HTML browser. Pagination di server (awal 25–50 item, parameter dibatasi), select kolom minimum untuk daftar; hindari full dataset tersimpan lagi sebagai JSON tombol/global state.
- [ ] Lazy-load detail modal, batch, komponen/varian dan dokumen saat diperlukan; batasi ukuran respons. Pencarian/pengurutan/filter dijalankan sebelum pagination dengan order stabil (tie-breaker unik). Gunakan query agregasi atau RPC bila terukur perlu; perubahan skema/RPC membutuhkan rencana migrasi terpisah.
- [ ] Usage count = produk unik, ED, summary status, dan pencarian harus akurat pada seluruh cakupan data yang diizinkan, bukan hanya halaman saat ini. Pertahankan company/tenant, row access, pemilihan batch terbaru dan kesimpulan, filter dokumen, dan data legacy.
- [ ] Uji navigasi antarhalaman, filter lintas halaman, halaman kosong, sort stabil, penambahan/edit/hapus dengan page aktif, modal dan akses admin/non-admin. Bandingkan dataset sintetis ukuran saat ini dan pertumbuhan 2x/5x; catat ukuran JSON/HTML, query, latency, dan peak RAM.

**DoD:** halaman tidak memuat detail keseluruhan master secara default; hasil filter/agregasi dan fungsi modal sama; memori saat dataset tumbuh terkendali. hasil pengukuran singkat dicatat.

### 8. Pipeline ZIP/PDF/XLSX

**Usulan branch:** `perf/document-generation-memory`; pecah per generator bila perlu.  
**Area:** `app/dip_documents.py`, `app/safe_fetch.py`, pipeline PDF Bab I–IV dan export Excel.

- [ ] Prioritas ZIP Bab II: route async di `app/dip_documents.py` mengumpulkan hingga lima PDF per bahan lewat `asyncio.gather`, melakukan render/ZIP sinkron langsung, dan mengembalikan bytes dari `BytesIO`. Bagian tersebut tidak memakai token pool (dependency auth dapat memakai token). Ukur isolated ZIP dan saat overlap; cap AnyIO tidak membatasi fetch atau buffer ZIP. Jika ZIP masih memicu OOM, majukan item ini tanpa menganggap hipotesis concurrency offload gugur. Ganti buffer ZIP penuh dengan temporary/spooled file yang lifecycle-nya mengikuti response; proses satu dokumen secara bertahap. Jangan memakai disk persisten yang diasumsikan tersedia; verifikasi kapasitas disk temporary dan cleanup termasuk client disconnect/cancel.
- [ ] Audit buffer fetch (chunks/join), PdfReader/PdfWriter dan openpyxl; batasi agregat bytes, concurrency, dan resource tanpa mengubah file output atau kontrak. Pertahankan allowlist/SSRF guard, timeout, limit byte dan tidak mengakses URL dari DB secara langsung.
- [ ] Optimasi ZIP bahan/admin, preview dan ekspor lain hanya jika profiling mengidentifikasi manfaat. Hindari asumsi streaming HTTP berarti generator tidak lagi menahan seluruh dokumen.
- [ ] Uji nama/order file ZIP, keberadaan dokumen wajib dan PERHATIAN bila berlaku, page count/teks/marker PDF, formula/kolom/styles XLSX, multi-company, kegagalan fetch, retry dan cleanup. Bandingkan isi secara semantik (byte-identik jika output memang deterministik) dengan fixture baseline. Test download selesai dan disconnect.

**DoD:** tidak ada regresi artefak; penurunan peak terbukti, disk/temp files terkontrol, hasil pengukuran singkat dicatat.

## 6. P4 — Worker/antrean (opsional, bukan komitmen)

### 9. Pisahkan workload berat

Hanya lanjut jika P1–P3 masih menunjukkan bahwa pekerjaan dokumen berat menyebabkan peak atau antrean tidak dapat ditangani aman di web service.

- [ ] Buat ADR ringkas: alternatif limiter sederhana, worker terpisah, biaya/kapasitas instance, queue persisten, storage output dan TTL. Hindari worker tambahan jika total resource/cost tidak sebanding manfaat.
- [ ] Jika disetujui: job ID idempotent, status/progress, retry/backoff/timeout, batas queue dan concurrency, ownership/tenant check, otorisasi unduh, retention/cleanup, safe fetch, serta failure/cancel/recovery. Web service tidak memegang hasil besar; pertahankan alur UI yang jelas.
- [ ] Uji isolasi, job overlap, retry tanpa duplikasi, restart worker, error storage, job tidak sah, pembersihan dan kompatibilitas UX. Ukur RAM total seluruh service, waktu selesai dan biaya; jangan menyebut RAM web turun apabila total beban justru memburuk tanpa mengukur.

**DoD:** keputusan go/no-go terdokumentasi; jika dibangun, hasil pengukuran singkat dicatat dan pengguna menyetujui konsekuensi infrastruktur. Default: tidak dijalankan.


## 7. Pengukuran yang realistis untuk developer tunggal

### Baseline / perbandingan minimum

- **Sekarang:** pakai grafik Render dan log sebelum perubahan (commit/kapan/RAM/limit/restart serta aktivitas yang relevan). Tidak memerlukan staging remote atau rangkaian eksperimen panjang terlebih dahulu.
- **Setiap PR:** targeted unit/smoke/test UI satu putaran dengan fixture sintetis, CI quality matrix, catat apa yang berjalan dan apa yang belum dapat diverifikasi. Bila staging tersedia, tes melalui launcher resmi, guard dan bucket terisolasi. Jika tidak, gunakan lokal/CI dengan dependency yang sama; jelaskan perbedaan OS/limit. Jangan menjalankan server development dengan env produksi.
- **Setiap rollout yang disetujui:** observasi natural traffic, idealnya sebelum/sesudah per aktivitas serupa. Ambil snapshot satu kali jika memadai; ulangi hanya jika noise/kondisi berubah atau dibutuhkan untuk membuktikan hasil. Catat perbedaan volume, uptime, warmup, commit dan konfigurasi. Delta dua kondisi yang berbeda bukan estimasi kausal. Jangan menunggu sampel perfect untuk mitigasi kecil yang sudah lolos test; jika hasil belum jelas, catat inconclusive. Tidak ada kewajiban mengisi B0–B9 atau tiga repetisi tiap fix.
- Jika perlu reproduksi concurrency/peak: lokal/staging dengan runtime/deps setara dan limit 512 MiB jika bisa; run terarah (single → overlap, gunakan fixture yang sama), monitor berhenti bila mendekati limit/error. Gunakan sampling lebih rapat sementara hanya di lingkungan aman. Tidak melakukan load test production.
- Minimum: RAM idle/peak/post-idle jika tersedia, jumlah restart/OOM, waktu request dan error (p95 bila cukup sampel). Tambahkan indikator spesifik: queue/token menunggu untuk limiter; jumlah GET/POST untuk variants/save lock; timer/thread/cache size untuk client/cache; peak memori/ukuran output untuk PDF/ZIP/XLSX. MiB = bytes/1,048,576; pisahkan RSS dari total container.
- Target operasional awal (bukan syarat palsu): headroom nyaman, tidak OOM pada workload yang diuji, antrean dan latency dapat diterima; usulan peak <= 80% limit jika realistis. Jika peak tinggi/error/latency memburuk, tentukan mitigasi berikutnya. OOM baru atau >90% lima sampel satu menit menjadi perhatian, tetapi OOM dapat terjadi tanpa grafik mencapai ambang.

Format cukup satu catatan ringkas per perubahan atau tabel berikut, tanpa kolom wajib yang tidak relevan:

| Perubahan / SHA | Kondisi dan periode | Sebelum → sesudah (RAM/limit, peak) | Restart/error, latency atau indikator terkait | Keputusan |
|---|---|---|---|---|
| Baseline kode sekarang | Render, penggunaan normal | Belum diisi | Belum diisi | Titik awal |
| Logging | OFF → ON | Belum diisi | Belum diisi | |
| Limiter | default → 6 token (uji) | Belum diisi | Belum diisi | |
| Berikutnya | Tambahkan saat dikerjakan | — | — | |

Untuk fix preventif, cukup hasil test (satu submit, flag false, bound cache) dan observasi bila tersedia. Jangan mengarang angka atau mengklaim tidak ada leak hanya karena satu run lulus.

## 8. Release gate, privacy dan batas pekerjaan

- Planning PR ini **dokumentasi saja**. Belum mengaktifkan staging, mengubah kode, konfigurasi, data, resource, merge, deploy, atau migrasi.
- Untuk implementasi gunakan branch/PR terpisah, static checks, regression relevan, CI quality hijau, review; rollout production hanya atas persetujuan pemilik repo. Untuk perubahan P1 yang kecil dan reversible, staging remote yang tidak tersedia bukan blocker absolut: catat keterbatasan dan minta persetujuan rollout bertahap setelah test lokal/CI. Untuk refactor berisiko, upload dan data/migrasi, tetap ikuti staging gate dan `AGENTS.md`; jangan bypass staging guard atau aturan migrasi.
- Smoke produksi setelah rollout hanya penggunaan normal/read-only yang diizinkan, tanpa data uji, load atau perubahan riil yang tidak diminta. Pantau memory, antrean, error dan restart. Jika regresi: matikan logging/restore limiter melalui prosedur konfigurasi yang disetujui atau rollback code terkait setelah memeriksa kompatibilitas skema; jangan membatalkan PR #148/migrasi secara menyeluruh.
- Upgrade kapasitas Render dapat menjadi mitigasi alternatif jika OOM berulang dan biaya disetujui, bukan pengganti diagnosis.
- Repo publik: dokumentasikan hanya hasil sintetis/non-sensitif. Jangan commit data/identifier pengguna/bisnis, raw logs, catatan aktivitas produksi, dump, internal project/account ID, signed URLs, credential/env atau file klien.

## 9. Checklist progres

- [ ] P1.1A Logging ringan + baseline historis
- [ ] P1.1B Threadpool limiter (6 token awal, evaluasi)
- [x] P1.2 Disposable client
- [x] P1.3 Save lock
- [x] P1.4 Bounded cache
- [ ] Review data dan putuskan prioritas P2 (percepat varian jika perlu)
- [ ] P2.5 Variants
- [ ] P2.6 Batch upload
- [ ] P3.7 Pagination
- [ ] P3.8 Dokumen
- [ ] Go/no-go P4.9 Worker berdasarkan bukti dan biaya
