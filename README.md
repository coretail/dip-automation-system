# Aplikasi Penyusun Dokumen Informasi Produk (DIP) Kosmetik

![Python Version](https://img.shields.io/badge/python-3.15.3-blue)
![Framework](https://img.shields.io/badge/framework-FastAPI-green)
![Database](https://img.shields.io/badge/database-Supabase-emerald)
![Status](https://img.shields.io/badge/status-Bab_I_to_IV_Selesai-brightgreen)

Sistem otomasi berbasis web untuk menyusun, mengelola, dan menggenerasi **Dokumen Informasi Produk (DIP) Kosmetik** sesuai dengan regulasi standar BPOM dan pedoman ASEAN Cosmetic Directive (ACD).

🌐 **Live Demo:** [https://dip-automation-system.onrender.com/](https://dip-automation-system.onrender.com/)
📄 **Panduan Sistem:** [panduan_dip_automation_system.md](panduan_dip_automation_system.md)

---

## 📌 Status Pengembangan Sistem (Update: 15 Oktober 2026)

| Modul / Fase | Fitur & Cakupan | Status |
| :--- | :--- | :---: |
| **Tema Tampilan (Theme System)** | Empat tema — **Light**, **Terra**, **Rose**, **Dark** — berbasis CSS token (`app/static/theme.css`, ±1.050 baris). Dibiarkan lewat `data-theme` di `<html>`, disimpan di `localStorage: heka-theme`, dan skrip anti-flash inline di `<head>` menerapkannya sebelum stylesheet termuat. Warna native form control (`<select>`, `<option>`, scrollbar, checkbox, date picker) mengikuti tema — bagian yang paling sering terlewat pada sistem tema berbasis Tailwind. `beforeprint`/`afterprint` memaksa tema light saat print lalu memulihkannya. Keyboard support penuh di menu tema (`Esc`, `↑`/`↓`, `Home`/`End`), `prefers-reduced-motion` dihormati. | ✅ **Selesai** |
| **Sidebar Navigasi** | Shell navigasi terpusat di `app/templates/_sidebar.html` + `app/static/sidebar.js` + `sidebar.css`. 10 menu, submenu **Administration** yang bisa dilipat, mode **collapsed** (persist ke `localStorage: sidebarCollapsed`) dengan tooltip, dan **drawer off-canvas** di mobile (≤767px). Auto-collapsed pada layar 768–1023px. Menu admin (Sampah, Administration) hilang total untuk non-admin. Badge merah jumlah mention di menu Notes. | ✅ **Selesai** |
| **Analisis PO** (`/po-analytics`) | Halaman analitik terpisah dari modul Produksi. KPI Total PO/qty, komposisi per kuartal, grafik donat proporsi per perusahaan, **grafik kombinasi batang + garis jumlah PO & qty pcs per kuartal per perusahaan** (dua sumbu), Top 5 produk menurut PO/qty, Top 5 produk belum ada Laporan Uji SIG, serta tabel rincian qty per produk dan per merek dengan selector 5/10/25/100 client-side. Filter **tahun**, **kuartal**, **urutan**, dan **tab per perusahaan** (`Semua` / `PT Erfi` / `PT Heka`). Banner amber "PO belum punya item" yang menyebutkan jumlahnya dan daftar nomor PO-nya — pemisahan eksplisit antara *PO tanpa item* dan *PO tidak ada*. | ✅ **Selesai** |
| **Filter & Pencarian Produksi** | `/purchase-orders` punya filter **tahun** (termasuk "Semua Tahun"), **kuartal** (Q1–Q4, default = kuartal berjalan WIB, dinaikkan ke kuartal tertinggi yang benar-benar berisi data), dan **perusahaan** — termasuk opsi **"Tanpa item"** untuk PO yang belum punya item, karena `purchase_orders` tidak punya kolom perusahaan. Disimpan di cookie `po_filter`. Pencarian realtime No. PO + nama produk. Pengurutan tanggal null diletakkan terakhir. | ✅ **Selesai** |
| **PO Rework** | Kolom `purchase_orders.jenis_po` (`migration/002_add_jenis_po.sql`) untuk menandai PO perbaikan/rework. Di `/po-analytics`, PO Rework **tetap dihitung sebagai jumlah PO** tetapi **qty pcs-nya tidak ikut dijumlahkan** — sehingga KPI PO dan qty tidak sama-sama naik. Diberi tanda lewat `migration/tag_rework_po.py`. Banner di analisis memberi tahu bila kolom ini belum ada di database. | ✅ **Selesai** |
| **Toolkit Migrasi Data** | Folder `migration/` berisi file SQL skema 001–019 (009 tidak dipakai) + skrip migrasi data & rollback + skrip audit/backfill storage (`audit_storage.py`, `backfill_r2_urls.py`, `verify_r2_readiness.py`). Skrip data tetap read-only secara default dan hanya menulis dengan `--execute --yes`. Lihat §Migrasi Data. | ✅ **Selesai** |
| **Manajemen Dokumen Perusahaan** | Halaman admin khusus (`/admin/company-documents`) untuk mengelola **7 jenis dokumen statis per-perusahaan** (NIB, Sertifikat CPKB, Surat Tidak Pidana, Protap No. Batch, Protap Pemeriksaan Produk Jadi, CV Safety Assessor, **SOP CPKB Pemeriksaan Bahan Baku**) yang dipakai lintas Bab I, III, dan IV saat generate PDF DIP. Upload file via UI (bucket `legal-documents` & `raw-material-docs`), upsert otomatis ke 5 tabel terkait, tercatat di `activity_logs`. Laporan Monitoring Efek Samping (NIES) adalah dokumen per-produk yang di-generate dari Tab Bab 4 — bukan dokumen statis perusahaan. | ✅ **Selesai** |
| **Spesifikasi Produk Jadi (PT Erfi)** | Form input spesifikasi QC produk jadi dengan template default 5 section, auto-fill dari Informasi Dasar (`no_na_produk`, `netto`, `acc_sampel`), generate PDF meniru format dokumen QC resmi PT Erfi. Tabel `product_finished_specs`. Hanya untuk `PT Erfi`; produk PT Heka mendapat 303 ke halaman edit. | ✅ **Selesai** |
| **Field Peringatan & Penyimpanan** | Field `peringatan` & `penyimpanan` di form Tambah/Edit Produk, otomatis muncul di dokumen Bab IV (Text Design), Formula Kualitatif & Kuantitatif, dan Export Excel — **hanya bila diisi** (bukan NULL, kosong, atau `-`). | ✅ **Selesai** |
| **Export Excel via Backend (openpyxl)** | Export Qualitative-Quantitative Formula (3 sheet: "Formula Nama Dagang", "Formula INCI Murni", "Text Design") di-generate di server. Warna header mengikuti perusahaan (`#FFCC99` Erfi / `#DCE6F1` Heka). Baris total memakai formula `=SUM()` asli, bukan angka statis. Bahan aktif disorot kuning. Kolom INCI hanya boleh melebar, tidak pernah menyempit. | ✅ **Selesai** |
| **Quantity & Satuan pada Batch Bahan Baku** | Kolom `quantity` & `quantity_unit` (dropdown: kg/gram/liter/ml/pcs/roll/drum) di form Tambah & Edit Batch, ditampilkan di tabel Log Kedatangan Batch. | ✅ **Selesai** |
| **Badge Produk Pemakai Bahan Baku** | Di halaman Bahan Baku, tiap baris menampilkan badge `usage_count` (dihitung per produk unik), bisa diklik untuk lihat daftar produk via modal. | ✅ **Selesai** |
| **Rate Limiting & Countdown Timer Login** | Proteksi brute-force pada `POST /login` (maks 5 percobaan/menit per IP) memakai `slowapi`. Halaman login menampilkan alert + countdown timer visual. Respons rate-limit sengaja **redirect 303 ke `/login?error=too_many_attempts`**, bukan 429, agar detail limiter tidak bocor. | ✅ **Selesai** |
| **Redesign Halaman Bahan Baku** | Tab Manajemen ED dengan indikator Sisa Hari (badge warna). Tab Log Kedatangan Batch: dokumen & aksi digabung jadi menu kebab, kolom Kesimpulan jadi ikon, wrap teks kolom Produsen. | ✅ **Selesai** |
| **Checklist DIP Dashboard — Badge Deep-Link** | Badge status tiap Bab (I–IV) jadi link langsung ke tab edit produk terkait (`#tab-bab1` dst), tombol "Lengkapi" terpisah dihapus. | ✅ **Selesai** |
| **Quick-Add Merk (Combobox Search)** | Dropdown Merk pada form Tambah/Edit Produk diganti jadi search-combobox dengan opsi "Tambah merk baru" via modal tanpa keluar halaman. | ✅ **Selesai** |
| **Fase 1: Core System** | Master Data Bahan Baku, Formula Builder, Qualitative-Quantitative (Qual-Quan) Report, Export Excel & Print-to-PDF | ✅ **Selesai** |
| **Fase 2a: Dokumentasi Bahan** | Manajemen Batch Bahan Baku (CoA, Sertifikat Halal), MSDS, Integrasi Supabase Storage | ✅ **Selesai** |
| **Dokumentasi Multi-Perusahaan** | Spesifikasi, MSDS & PDF spesifikasi asli supplier disimpan per perusahaan, kop surat & SOP CPKB per perusahaan pada dokumen DIP. Bila satu perusahaan tidak punya baris dokumen, field-nya **dikosongkan** — bukan jatuh ke data perusahaan lain. | ✅ **Selesai** |
| **Spesifikasi & Pemeriksaan QC per Batch** | Input parameter spesifikasi bahan + catatan pemeriksaan fisik/scan QC & parameter uji laboratorium aktual per batch. Pada **PDF gabungan Bab II** dipakai dengan aturan berbeda: Spek hanya dari PDF, Catatan Pemeriksaan dari PDF atau data batch. | ✅ **Selesai** |
| **Modul Produksi (PO & Batch Produksi)** | Menu **Produksi**: buat Purchase Order (header **tidak bisa diedit/dihapus** lewat aplikasi), buat batch produk jadi, dan input item PO per batch. Item bisa diedit & dihapus; nomor urut item **tidak pernah diurutkan ulang** setelah penghapusan. Tabel `purchase_orders`, `purchase_order_items`, `product_batches`. | ✅ **Selesai** |
| **Modul Notes Tim** | Menu **Notes**: catatan kerja tim dengan `@mention` pengguna serta token referensi produk (`#`), bahan baku (`/`), dan merk (`!`) yang menyimpan UUID sehingga tetap valid meski nama berubah. Badge notifikasi di navbar (polling 30 detik), tandai selesai / buka lagi, hapus note milik sendiri (atau oleh admin). | ✅ **Selesai** |
| **Generator Monitoring Efek Samping (NIES)** | Laporan cosmetovigilance per semester per produk, di-generate dari tab Bab 4 dan **ditambahkan (append) ke PDF sebelumnya**, bukan menimpa. Dilindungi `asyncio.Lock` per produk. | ✅ **Selesai** |
| **Sampah & Restore Produk** | Hapus produk tidak langsung hilang: ditandai soft delete (`products.is_deleted` + `deleted_at`). Menu **Sampah** (`/admin/trash`, khusus Admin) berisi produk terhapus + tombol restore. | ✅ **Selesai** |
| **Varian Komposisi Bahan Baku** | Bahan baku tipe Komposit bisa punya beberapa varian komposisi dengan satu varian default. Baris formula menyimpan `variant_id`; varian yang sudah dipakai formula tidak bisa dihapus. | ✅ **Selesai** |
| **Laporan INCI Breakdown** | `/products/{id}/inci-breakdown/report` — rekap INCI/CAS dari seluruh bahan baku dalam formula. | ✅ **Selesai** |
| **Status Presence 3 Tingkat** | `/admin/users` punya status **Online** (heartbeat ≤ 90 dtk), **Idle** (tidak ada aktivitas ≤ 5 menit), dan **Offline**, lengkap dengan badge + filter dan counter. Ditambah konsep **akun terproteksi** (`profiles.is_protected`). | ✅ **Selesai** |
| **Cek Kelengkapan Dokumen Bahan Baku** | Tab "Cek Kelengkapan Dokumen" di halaman Bahan Baku — matriks status per perusahaan, preview PDF inline, **Download Folder PT Erfi / PT Heka** (`GET /raw-materials/documents/download-zip?perusahaan=...`, 3/menit), dan ikon ZIP per bahan/perusahaan (`GET /raw-materials/{id}/documents/download-zip?perusahaan=...`, 10/menit). ZIP per bahan berisi maksimal 5 PDF datar, fallback manual PDF untuk Spek/CPBB, serta `PERHATIAN.txt` untuk dokumen yang belum tersedia/gagal. Unduhan mengembalikan `404` bila bahan tidak ada/terhapus atau tidak punya dokumen/input manual. | ✅ **Selesai** |
| **Keamanan & User System** | Dual Auth (Username/Email), Admin Control Panel, Self-Register dimatikan, RBAC (`admin`/`staff`), HTTP-Only Cookies, Session Expire Warning, validasi keunikan username case-insensitive. | ✅ **Selesai** |
| **Generator Bab I DIP** | Kelengkapan Administrasi — cover/checklist + merge lampiran jadi satu PDF. | ✅ **Selesai** |
| **Generator Bab II DIP** | Data Mutu & Keamanan Bahan Kosmetika. **PDF gabungan** disusun berurutan: Checklist → SOP CPKB → **maksimal 1 halaman per bahan baku** (Spek PDF + Catatan Pemeriksaan dikomposisi dalam satu halaman) → **section seluruh COA** (setelah semua bahan baku) → 2 daftar dokumen yang belum terlampir. **PDF gabungan tidak menyertakan Halal & MSDS.** | ✅ **Selesai** |
| **Generator Bab III DIP** | Data Mutu Produk Jadi — breakdown formula + lampiran. Lampiran poin 5 (SAPJ) & 6a (SPJ) **dipilih berbeda per perusahaan** agar urutan halaman tetap sesuai checklist. | ✅ **Selesai** |
| **Generator Bab IV DIP** | Data Keamanan Produk — cover + lampiran poin 1-4 + **halaman Text Design disisipkan sebelum desain kemasan** agar urutan halaman sesuai checklist. | ✅ **Selesai** |
| **Checklist Kelengkapan DIP (Dashboard)** | Matriks kelengkapan Bab I–IV per produk + progress DIP (%) + status legalitas NA. | ✅ **Selesai** |
| **FSP (Form Pengajuan Sample Produk)** | CRUD pengajuan sample, auto-generate kode `FSP/DD-MM-YYYY/X.Y`, nomor revisi otomatis, preview & cetak. | ✅ **Selesai** |
| **Manajemen Brand** | Tambah brand, upload dokumen Hak & Lisensi Merk per brand, plus quick-add via modal. | ✅ **Selesai** |
| **Hardening Audit Trail** | Tutup 7 operasi berisiko tinggi yang sebelumnya **tidak tercatat sama sekali**: buat/hapus user, ganti role, reset password, tambah merk, upload dokumen merk, dan create/edit/delete FSP. Migration `003_activity_log_audit_hardening.sql` menambah 7 kolom konteks (`outcome`, `source`, `ip_address`, `user_agent`, `route`, `http_method`, `request_id`), 4 index investigasi (sebelumnya tabel hanya punya primary key), dan 2 `CHECK`. Perilaku **fail-open** — kegagalan audit tidak membatalkan operasi bisnis. | ✅ **Selesai** |
| **Activity Log & Uptime Monitor** | Riwayat aktivitas di tabel `activity_logs` + log terminal; endpoint `/health` (GET & HEAD). | ✅ **Selesai** |
| **Edit Produk Multi-Tab (Bab 1–4)** | Halaman Edit Produk **6 tab**: Informasi Dasar, Bab 1, Bab 2, Bab 3, Bab 4, dan **Lampiran** (PDF pendukung non-DIP per produk). | ✅ **Selesai** |
| **Lampiran Produk (Non-DIP)** | Menu Lampiran di halaman Edit Produk: unggah PDF pendukung yang **bukan** bagian dokumen DIP — 5 kategori (Form ACC Sample, Catatan Formula R&D, Catatan Formula Trial & Perubahan, Surat Pengajuan Uji Sample, Lain-lain), maks 10 file × 10 MB per produk, tersimpan di bucket privat `product-attachments` (`migration/004_create_product_attachments.sql`). Hanya pengunggah atau Admin yang boleh mengubah/menghapus; preview via signed URL 1 jam; badge jumlah lampiran pada kartu Dashboard. | ✅ **Selesai** |
| **Isolasi Staging (Fail-Closed)** | Mode `DIP_APP_ENV=staging` dengan `.env.staging` terpisah + guard `app/staging_guard.py` & `app/staging_preflight.py`: startup ditolak bila target koneksi bukan project staging yang eksak, sehingga staging mustahil salah-sasaran ke database produksi. Peluncur khusus `scripts/run_staging_8017.py` (127.0.0.1:8017). | ✅ **Selesai** |

---

## ✨ Fitur Utama

### 1. Database & Manajemen Bahan Baku
* **Master Data Bahan Baku:** Penyimpanan terpusat untuk INCI Name, nama dagang, fungsi, nomor CAS, supplier, dan batasan regulatori.
* **Dokumentasi per Perusahaan:** Spesifikasi, MSDS, dan PDF spesifikasi asli supplier tersimpan per perusahaan lewat `raw_material_company_docs`, sehingga dokumen legal tidak pernah tertukar antar-perusahaan.
* **Manajemen Batch & Dokumen:** Mengunggah CoA, Sertifikat Halal, MSDS, dan Laporan Pemeriksaan ke setiap batch.
* **Spesifikasi & Pemeriksaan QC per Batch:** Input parameter spesifikasi, catatan pemeriksaan fisik/scan QC (PDF), dan parameter uji laboratorium aktual. **Perbedaannya:** pada **PDF gabungan Bab II** Spek **hanya diambil dari PDF** (`spec_sheet_file_url`) dan tidak pernah digenerate dari `spec_parameters`, sedangkan **Catatan Pemeriksaan** memakai PDF bila ada, dan bila tidak ada digenerate dari data batch. Pada **versi ZIP** keduanya memakai PDF-dulu-fallback-teks.
* **Varian Komposisi:** Bahan baku tipe Komposit dapat memiliki beberapa varian komposisi, satu ditandai default; baris formula dapat menunjuk varian tertentu. Resolusi varian punya rantai fallback 5 tingkat (variant_id eksplisit → varian default → varian pertama → komponen legacy tanpa `variant_id` → kosong) sehingga data lama tidak pernah membuat breakdown hilang diam-diam.
* **Status Batch:** Tombol **"Dipakai"** / **"Dimusnahkan"** pada log kedatangan batch. Batch dengan `kesimpulan = "lab"` tidak pernah dijadikan batch referensi.
* **Tab Cek Kelengkapan Dokumen:** Matriks status kelengkapan dokumen per perusahaan dengan preview PDF inline.
* **Formula Builder:** Kalkulasi otomatis persentase bahan (pembulatan presisi via `Decimal`) dan pemeriksaan batasan regulasi.
* **Edit Produk Multi-Tab:** 6 tab (**Informasi Dasar, Bab 1, Bab 2, Bab 3, Bab 4, Lampiran**). Tab **Bab 2** memuat form susunan formula, status dokumen pendukung tiap bahan baku, dan lampiran SOP CPKB perusahaan. Tab **Lampiran** mengelola PDF pendukung non-DIP per produk (lihat §8).

### 2. Antarmuka, Tema & Navigasi
* **Shell terpusat:** Seluruh halaman aplikasi mewarisi `base.html`, yang menyediakan 4 block (`html_class`, `title`, `head_extra`, `content`) dan menyertakan `_sidebar.html`.
* **Sistem 4 tema** dengan arsitektur dua lapis: **lapisan token** (satu blok CSS per tema, semua nilai warna nyata) dan **lapisan pemetaan** (utility class Tailwind → token, ditulis sekali, tanpa literal warna, memakai `!important` agar mengalahkan Tailwind CDN). Rinciannya di [panduan §4.13](panduan_dip_automation_system.md#413-sistem-tema--tampilan-aplikasi).
* **Sidebar responsif:** mode collapsed + tooltip, drawer off-canvas di mobile, submenu Administration yang terlipat, dan badge mention pada Notes.
* **Dark mode tanpa flash:** skrip inline sinkron di `<head>` menerapkan tema sebelum stylesheet pertama termuat, sehingga tidak ada kedipan tema putih.
* **Aksesibilitas:** `aria-expanded`/`aria-controls`/`aria-current` pada navigasi, `role="menu"`/`menuitemradio` pada pemilih tema, focus ring eksplisit, penghormatan `prefers-reduced-motion`, dan tooltip yang juga terpicu oleh fokus keyboard.

### 3. Analitik Produksi (PO)
* **Modul Produksi** (`/purchase-orders`): membuat header PO (No. PO unik, Tanggal PO, Qty pcs), membuat batch produk jadi, dan mencatat item PO per batch.
* **Filter & pencarian:** tahun (termasuk "Semua Tahun"), kuartal (Q1–Q4, default kuartal berjalan), perusahaan (termasuk opsi "Tanpa item"), pencarian realtime No. PO + nama produk, dan pengurutan dengan tanggal null diletakkan terakhir. Filter disimpan di cookie `po_filter` supaya bertahan antar halaman.
* **Aturan validasi:** batch harus milik produk yang dipilih; nomor PO yang sudah ada ditolak dengan redirect ke PO yang ada; input angka/tanggal tidak valid ditolak dengan pesan jelas; bentrokan nomor urut item di-*retry* otomatis.
* **Analisis PO** (`/po-analytics`): seluruh angka dihitung dengan aturan yang eksplisit dan berbeda per tabel sumber — **KPI Total PO & qty** dari header `purchase_orders`; **atribusi produk/perusahaan** dari `purchase_order_items`; **metadata produk** dari `products`; dan **tidak ada** yang membaca `product_batches`. Atribut `qty_pcs` pada grafik per perusahaan selalu berasal dari header PO dan **perhitungannya unik per PO**, sehingga satu PO dengan dua produk tidak terhitung dua kali.
* **Transparansi data:** analisis membedakan secara eksplisit antara perusahaan dengan **0 PO** (memang tidak ada) dan perusahaan dengan **0 PO teratribusi** (PO-nya ada tapi belum punya item), serta menampilkan banner amber berisi jumlah dan nomor PO yang belum punya item. PO Rework dihitung sebagai PO tapi tidak menambah qty.

### 4. Generator Dokumen DIP Bab I–IV
Bab I, III, dan IV di-generate dengan satu pendekatan: halaman cover/checklist di-render dari template Jinja2 lalu dikonversi ke PDF (`xhtml2pdf`), kemudian di-*merge* dengan lampiran (diunduh dari Supabase Storage) memakai `pypdf` menjadi satu berkas PDF utuh. **Bab II berbeda:** halaman bahan bakunya disusun lewat *komposisi layout* (`app/bab2_pdf.py`) — judul section dan label digambar langsung via content stream pypdf, lalu PDF sumber diskalakan proporsional dan ditempel di dalam kotak yang tersedia.
* **Bab I — Kelengkapan Administrasi:** NIB, Sertifikat CPKB, Hak & Lisensi Merk (per brand **dan per perusahaan**), Surat Tidak Pidana, No. Notifikasi BPOM.
* **Bab II — Data Mutu & Keamanan Bahan:** menarik seluruh bahan baku unik pada formula beserta batch terbaru per perusahaan. Urutan section pada **PDF gabungan**: (1) Checklist, (2) SOP CPKB perusahaan, (3) satu halaman per bahan baku berisi Spek + Catatan Pemeriksaan — jika keduanya tersedia keduanya **tetap satu halaman**, dan PDF sumber multi-halaman ditata **berdampingan di dalam kotak yang sama** agar tidak ada data yang hilang maupun halaman tambahan, (4) section COA — seluruh COA dikumpulkan **setelah semua bahan baku selesai**, masing-masing dengan header nama bahannya, (5) daftar bahan baku tanpa Spek & Catatan Pemeriksaan, (6) daftar bahan baku dengan COA belum terlampir.
  Bahan baku yang tidak memiliki Spek **dan** tidak memiliki Catatan Pemeriksaan **tidak mendapat halaman kosong**; namanya masuk daftar nomor 5. Section daftar kosong tidak pernah dicetak.
  Tersedia tombol *Preview Bab 2* yang memakai **generator yang sama persis** dengan tombol download, hanya berbeda header (`inline` vs `attachment`).
* **Bab III — Data Mutu Produk Jadi:** breakdown kualitatif-kuantitatif formula; total persentase dihitung di Python (bukan di template) agar dijamin konsisten dengan penjumlahan baris tabel. Lampiran poin 5 & 6a dipilih berbeda per perusahaan agar urutan halaman tetap sesuai checklist.
* **Bab IV — Data Keamanan Produk:** cover + lampiran poin 1-4 + **halaman Text Design disisipkan sebelum desain kemasan** agar urutan halaman sesuai checklist.
* **Checklist Kelengkapan DIP di Dashboard:** matriks kelengkapan Bab I–IV per produk lengkap dengan progress DIP (%) dan status legalitas NA.

### 5. FSP (Form Pengajuan Sample Produk)
* Form digital dengan kode otomatis berformat `FSP/DD-MM-YYYY/X.Y` (zona waktu WIB) serta **nomor revisi otomatis** per produk. `brand_id = "new"` otomatis membuat producer + brand dan menyimpannya sebagai `draft_producer`/`draft_brand`. Pencarian pada daftar melewati `sample_code` **atau** `product_name`.

### 6. Spesifikasi Produk Jadi (PT Erfi)
* **Form Input Spesifikasi QC:** 5 *section* template standar (Pemerian, Pengemasan Primer & Sekunder, Uji Mikrobiologi, Uji Cemaran Logam), auto-fill dari Informasi Dasar Produk, generate PDF QC resmi yang meniru format PT Erfi, tersimpan di `product_finished_specs` dan terintegrasi sebagai lampiran Bab III DIP.

### 7. Keamanan & Manajemen Pengguna
* **Dual-Option Login:** masuk memakai **Username** atau **Email resmi**. Username dicocokkan ke `profiles.full_name` (case-insensitive); bila username tidak ditemukan di `profiles`, login **ditolak** (tidak ada fallback domain kantor). Akun PT Heka yang belum terdaftar di `profiles` sebaiknya login memakai **email resmi**. Keunikan `full_name` dijaga case-insensitive saat pembuatan akun.
* **Cookie sesi:** `access_token` HTTP-Only, `SameSite=Lax`, umur cookie 24 jam; token JWT-nya valid 4 jam (dikelola Supabase Auth). Bila kedaluwarsa, handler 401 mengarahkan ke `/login?warning=session_expired`.
* **Pendaftaran mandiri dimatikan.** Akun hanya dibuat Admin. Halaman login, tombol logout, dan setiap link logout meminta konfirmasi.
* **Admin Control Panel** (`/admin/users`): tambah akun, reset password, ubah role, hapus akun, plus **Status Kehadiran 3 tingkat** (Online ≤ 90 dtk · Idle ≤ 5 menit · Offline) dengan badge, filter, counter, dan auto-refresh 15 detik. Akun bertanda `is_protected` tidak dapat diubah/dihapus admin lain.

### 8. Manajemen Brand, Produksi & Ekspor
* Tambah brand, update dokumen **Hak & Lisensi Merk** per brand per perusahaan, quick-add via modal.
* **Modul Produksi** (`/purchase-orders`), **Modul Analitik PO** (`/po-analytics`), dan **Modul Notes Tim** (`/notes`).
* **Lampiran Produk** (`/products/{id}/lampiran`): unggah PDF pendukung non-DIP per kategori (maks 10 file × 10 MB) ke bucket privat `product-attachments`; izin ubah/hapus hanya untuk pengunggah atau Admin, preview via signed URL 1 jam, dan badge jumlah lampiran di kartu Dashboard.
* Export laporan Qualitative-Quantitative Formula ke Excel (3 sheet, generate di server via `openpyxl`) dan cetak ke PDF lewat `window.print()`.

### 9. Activity Log & Monitoring
* **Activity Log:** Seluruh aksi penting tercatat di tabel `activity_logs` dan dicetak berformat ke terminal server (timestamp WIB) dengan badge aksi (`🟢 CREATED`, `🟡 UPDATED`, `🔴 DELETED`, plus `🔑 PASSWORD RESET`, `📎 UPLOADED`, dan lainnya). Perubahan field teks logged sebagai pasangan nilai lama → baru; perubahan dokumen logged sebagai catatan *"File diganti"* karena upload menimpa di tempat sehingga URL tidak berubah.
* **Konteks request:** setiap log dari route internal juga menyimpan `outcome` (`success`/`rejected`/`failed`), `ip_address`, `user_agent`, `route`, `http_method`, dan `request_id` —_request ID dipakai bersama semua baris log dari satu request_.
* **Penolakan tetap dicatat:** percobaan yang ditolak validasi atau proteksi role dicatat dengan `outcome='rejected'`, karena untuk keamanan sama pentingnya dengan keberhasilan.
* **Kebijakan redaksi data:** password **tidak pernah** masuk payload (hanya catatan bahwa aksi dilakukan); email pada pembuatan akun disamarkan sebagian (`b**o@erfi.com`) dengan panjang username tetap dipertahankan agar panjang akun tidak bocor.
* **Nilai lama diambil sebelum penghapusan**, sehingga `delete_user` dan `delete_sample_submission` tetap bisa direkonstruksi meski baris target sudah hilang.
* **Fail-open:** kegagalan insert log tidak membatalkan operasi bisnis; error tetap dicetak ke terminal.
* **Log portal publik:** Setiap pembukaan link publik `/dip/{slug}` mencatat IP, User-Agent, dan username ke `public_link_audits`, dengan fallback ke `activity_logs` bila tabel khusus belum ada, dan dicetak real-time ke terminal.
* **Web Uptime Monitor:** Endpoint `/health` (GET & HEAD).
* **Penyaringan log:** access log dari lima poller berfrekuensi tinggi (`/health`, heartbeat presence, unread-count mention, presence admin, notifikasi ED) disaring agar terminal tetap terbaca.

---

## 🛠️ Tech Stack

* **Backend:** Python 3.15.3 (dipin via `.python-version`), FastAPI, Uvicorn, `slowapi` (rate limiting)
* **Database & Storage:** Supabase (PostgreSQL, Supabase Storage) — satu klien global memakai service role
* **Frontend:** Jinja2 Templates, HTML5, Tailwind CSS v4 (`@tailwindcss/browser`), JavaScript (vanilla, tanpa build step)
* **Document Generation:** `xhtml2pdf` (render HTML ke PDF), `pypdf` (merge PDF **dan komposisi layout halaman Bab II**), `openpyxl` (export Excel)
* **HTTP Client:** `httpx` (async, untuk fetch lampiran dari Supabase Storage)
* **Integrasi AI (opsional):** Google Gemini API untuk kalimat sapaan di halaman login. Nonaktif bila `GEMINI_API_KEY` tidak diisi.

### Versi dependensi (`requirements.txt`)

Semua dipin dengan versi exact:

| Paket | Versi | Paket | Versi |
|---|---|---|---|
| `fastapi` | 0.141.1 | `xhtml2pdf` | 0.2.20 |
| `starlette` | 1.6.0 | `pypdf` | 6.21.4 |
| `uvicorn` | 0.53.0 | `httpx` | 0.28.1 |
| `supabase` | 2.31.0 | `slowapi` | 0.1.10 |
| `boto3` | 1.43.115 | `python-slugify` | 9.0.0 |
| `pydantic-settings` | 2.16.0 | `openpyxl` | 3.1.5 |
| `jinja2` | 3.1.6 | `tzdata` | 2026.4 |
| `python-multipart` | 0.0.32 | | |

> ⚠️ **Dua paket yang diimpor tapi tidak tercantum di `requirements.txt`:**
>
> * **Pillow** (`PIL`) — dipakai untuk mengukur lebar logo dan me-*flatten* PNG RGBA ke latar putih (file PNG RGBA tidak bisa dirender `xhtml2pdf` tanpa itu). Kedua pemanggilannya dibungkus `try/except` dan jatuh ke lebar logo tetap, jadi fiturnya boleh tidak terpasang.
> * **python-dotenv** (`dotenv`) — dipanggil `load_dotenv()` di `app/config.py` **tanpa penjaga** (hanya pada jalur produksi; mode staging tidak memanggil dotenv sama sekali), padahal `pydantic-settings` sudah membaca `.env` sendiri. Akibatnya lingkungan produksi yang benar-benar belum memasangnya akan gagal saat start.
>
> Tambahkan keduanya bila ingin instalasi bersih.

### Aset pihak ketiga via CDN (dimuat di browser)

| Aset | Versi | Dipakai di |
|---|---|---|
| `@tailwindcss/browser` | `@4` | seluruh halaman aplikasi, Public Hub |
| Font Awesome `css/all.min.css` | 6.4.0 | seluruh halaman |
| Chart.js UMD | 4.4.3 | `/po-analytics` saja |

> ℹ️ Tidak ada atribut `integrity`/`crossorigin` pada skrip CDN, dan aplikasi memang tidak memasang header CSP — yang konsisten dengan keberadaan skrip inline (anti-flash tema, notifikasi ED, sapaan) dan Tailwind browser build yang mengevaluasi CSS saat runtime. Escaping dilakukan per-sink: nilai tak tepercaya masuk lewat `textContent`, dan hanya nilai yang lolos helper `escapeHtml` yang disisipkan sebagai HTML.

---

## 🚀 Panduan Pengoperasian Lokal

### 1. Prasyarat
* Python 3.15.3 (lihat `.python-version`)
* Akun Supabase (untuk URL Database dan Service Role Key)

### 2. Kloning Repository & Instalasi

```bash
git clone https://github.com/coretail/dip-automation-system.git
cd dip-automation-system

# Windows PowerShell (interpreter Python 3.15.3):
py -3.15 -m venv venv\runtime315
.\venv\runtime315\Scripts\python.exe -m pip install -r requirements.txt -r requirements-ci.txt
# Linux/macOS:
python3.15 -m venv venv
source venv/bin/activate
python -m pip install -r requirements.txt -r requirements-ci.txt
```

> Disarankan juga memasang **Pillow** dan **python-dotenv** yang belum tercantum di `requirements.txt` (lihat catatan di atas).

### 3. Konfigurasi Environment Variables (.env)

```
SUPABASE_URL=https://your-supabase-project-id.supabase.co
SUPABASE_SERVICE_ROLE_KEY=your-supabase-service-role-key

# Opsional di mode produksi (tidak dipakai kode aplikasi) — WAJIB diisi saat mode staging.
SUPABASE_KEY=your-supabase-anon-key

# Opsional — hanya untuk fitur sapaan AI di halaman login.
GEMINI_API_KEY=your-google-gemini-api-key

# Opsional — jumlah proxy tepercaya di depan app untuk audit IP client (SEC-05).
# Default 1 (Render edge). Rentang valid 0..5; nilai invalid -> default 1.
# 0 = abaikan X-Forwarded-For/X-Real-IP (pakai IP peer langsung saja).
TRUSTED_PROXY_HOPS=1
```

> Catatan: `SUPABASE_KEY` (anon/public) bersifat opsional **di mode produksi** dan tidak dipakai kode aplikasi; seluruh akses database memakai `SUPABASE_SERVICE_ROLE_KEY` (melewati RLS), termasuk login dan pencarian username. Service role key punya hak penuh — **jangan pernah** ditaruh di sisi browser atau di-commit ke repository. Di **mode staging**, `SUPABASE_KEY` wajib diisi (guard menolak startup bila kosong).

> Catatan `TRUSTED_PROXY_HOPS` (SEC-05): dipakai `_client_ip` untuk mengambil IP client yang benar-benar asli dari sisi **kanan** `X-Forwarded-For` (jumlah hop = proxy tepercaya di depan app). Nilai default `1` sesuai Render edge. Set ke `0` bila app TIDAK di belakang proxy (jangan percaya XFF sama sekali). Nilai di luar `0..5` atau non-integer memicu peringatan log dan jatuh ke `1`.

### 4. Jalankan Aplikasi

**Perintah development lokal (wajib lewat launcher staging agar guard isolasi staging/produksi aktif):**

```bash
# Windows PowerShell:
.\venv\runtime315\Scripts\python.exe scripts/run_staging_8017.py
# Linux/macOS:
python scripts/run_staging_8017.py
```

Launcher membaca `.env.staging` sebagai sumber tunggal, memvalidasi sebelum import app (tanpa mencetak secret), dan melayani di `127.0.0.1:8017` tanpa reload. Lihat `.env.staging.example` untuk template dan salin ke `.env.staging` lalu isi nilai staging secara lokal; jangan commit file tersebut.

> ⚠️ `uvicorn app.main:app` langsung **dilarang** untuk development/testing lokal: `app/config.py` memilih `.env` produksi saat tidak ada mode staging, dan sejak guard G-11 (`app/env_guard.py`) proses tanpa `DIP_APP_ENV` yang menemukan file `.env` ditolak saat import. Menjalankan aplikasi langsung hanya untuk produksi yang disengaja dengan `DIP_APP_ENV=production` (mis. Render, yang tidak punya file `.env`).

### 4a. Detail Lingkungan Staging

Mode staging diaktifkan dengan `DIP_APP_ENV=staging` + file `.env.staging` (contoh: `.env.staging.example`), diluncurkan lewat `python scripts/run_staging_8017.py` (melayani di `127.0.0.1:8017`). Dua guard fail-closed (`app/staging_guard.py`, `app/staging_preflight.py`) menolak startup bila `SUPABASE_URL` tidak menunjuk project staging yang eksak — sehingga staging mustahil salah-sasaran ke database produksi. Bedanya dengan produksi: `.env` produksi bukan sumber konfigurasi (hanya env proses + `.env.staging`), dotenv tidak dipanggil, dan **`SUPABASE_KEY` wajib** diisi.

#### Render staging dan benchmark Python

Untuk layanan `dip-automation-system-staging`, gunakan start command `python scripts/run_render_staging.py` dari root repo dan health check `/health`. Atur deployment manual, compute setara produksi, satu instance, dan environment khusus staging dengan `DIP_APP_ENV=staging`, `STORAGE_BACKEND=dual`, serta `R2_BUCKET_SUFFIX=-stg`. Tetapkan `PYTHON_VERSION=3.11.18` untuk baseline A dan `PYTHON_VERSION=3.15.3` untuk kandidat upgrade. Launcher membaca konfigurasi dari environment layanan dan bind satu worker ke `0.0.0.0:$PORT`. Log `STAGING PREFLIGHT PASS` mencatat versi Python. Log `STAGING SERVER READY` mencatat durasi proses sampai listener siap dan peak RSS dalam KiB.

`Server-Timing: app;dur=…` mengukur waktu sampai header respons dikirim. Log `request_timing` mencatat durasi sampai handler ASGI selesai dan memakai pola route. Untuk membandingkan runtime, pakai fixture Bab I, resource, worker, dan konfigurasi yang sama.

- `python scripts/benchmark_python_upgrade.py import` mengukur import dalam 20 proses baru dengan konfigurasi dummy dan jaringan diblokir.
- `python scripts/benchmark_python_upgrade.py local --product-id <UUID>` menambahkan 20 restart melalui launcher staging lokal serta sampel PDF pertama dan PDF berikutnya pada tiap restart. Pasang `psutil` di interpreter benchmark untuk mengambil RSS saat `/health` siap. Kosongkan port `8017` sebelum run.
- Untuk PDF, sediakan cookie `access_token` akun staging berizin lewat `DIP_BENCHMARK_ACCESS_TOKEN` di environment proses benchmark. Gunakan UUID produk fixture staging yang tetap selama perbandingan.
- Setelah setiap restart Render, jalankan `python scripts/benchmark_python_upgrade.py render --product-id <UUID> --startup-ms <MS> --peak-rss-kib <KIB>` dari shell layanan staging, dengan angka dari log instance baru. Jalankan sebelum ada permintaan PDF lain dan simpan masing-masing keluaran JSON ke laporan terpisah. Tambahkan `--warm 20` pada restart kelima. Gabungkan hasil dengan `python scripts/benchmark_python_upgrade.py combine-render run1.json run2.json run3.json run4.json run5.json`. Laporan menyajikan median, minimum, dan maksimum, serta p95 untuk seri dengan minimal 20 sampel.

### 5. Skema Database Awal

Skema produksi tidak dikelola otomatis. Jalankan file SQL di folder `migration/` secara manual melalui Supabase SQL Editor, berurutan:

| Nomor | File | Fungsi | Dampak bila belum dijalankan |
|---|---|---|---|
| 001 | `migration/001_create_purchase_orders.sql` | Membuat `purchase_orders` + `purchase_order_items` (FK `RESTRICT`). ⚠️ **Tidak membuat `product_batches`** — tabel itu harus sudah ada | Modul Produksi/PO tidak berfungsi (tabel tidak ada) |
| 002 | `migration/002_add_jenis_po.sql` | Menambah kolom `purchase_orders.jenis_po` untuk PO Rework | PO Rework tidak bisa ditandai; analitik PO menghitung seluruh qty tanpa pemisahan rework |
| 003 | `migration/003_activity_log_audit_hardening.sql` | Menambah 7 kolom konteks request & verdict ke `activity_logs`, 4 index investigasi, 2 `CHECK`, `REVOKE` dari `anon`/`authenticated`, memperbaiki FK `actor_id` ke `ON DELETE SET NULL` | Audit trail tanpa konteks request; hapus user yang punya log gagal |
| 004 | `migration/004_create_product_attachments.sql` | Membuat tabel `product_attachments` (lampiran produk privat non-DIP) + view `product_attachment_counts`, RLS aktif, `CHECK` ukuran file ≤ 10 MB | Lampiran produk privat tidak bisa disimpan |
| 005 | `migration/005_null_legacy_brand_merk_columns.sql` | Mengosongkan kolom legacy `brands.hak_merk_file_url` / `lisensi_merk_file_url` | Pre-check backfill storage terganggu (link mati) |
| 006 | `migration/006_create_product_formula_presence.sql` | View `product_formula_presence` (produk yang punya minimal satu baris formula) | Dashboard checklist Bab II bisa salah tampil "Kosong" karena batas PostgREST |
| 007 | `migration/007_add_public_access_capability.sql` | Menambah `public_access_enabled`, `public_access_token`, `public_access_revoked_at`, `bpom_registered_link` + index token | Portal publik `/dip` gagal (kolom tidak ada; fail-closed → 404 untuk semua) |
| 008 | `migration/008_products_soft_delete_contract.sql` | Kontrak soft delete: kolom `is_deleted`/`deleted_at`, CHECK konsistensi, index | Produk di Sampah tidak konsisten; query sampah/dashboard tanpa index |
| 010 | `migration/010_replace_product_formula.sql` | Fungsi atomik `replace_product_formula` (transaksi DELETE+INSERT) | Penyimpanan formula Bab 2 gagal dengan pesan "fungsi transaksi belum terpasang" |
| 011 | `migration/011_add_profile_display_name_and_avatar.sql` | Kolom `display_name`, `avatar_path`, `avatar_updated_at` di `profiles` + CHECK constraint | Nama tampilan & foto profil tidak tersedia |
| 012 | `migration/012_add_batch_mengetahui_signer.sql` | Kolom `mengetahui_signer` (nullable `text`) di `raw_material_batches` — penandatangan "Mengetahui (Kepala QC)" | Fitur baru belum tersedia (belum dijalankan) |
| 013 | `migration/013_replace_raw_material_components.sql` | Fungsi atomik `replace_raw_material_components` (transaksi DELETE+INSERT komponen INCI) | Edit komponen gagal dengan pesan error dan komponen tidak berubah (fail-safe) |
| 014 | `migration/014_add_raw_material_journal_link.sql` | Kolom `journal_link` (nullable `text` + CHECK: URL http(s), maks 2048 karakter) di `raw_materials` | Link jurnal/literatur keselamatan bahan baku tidak bisa disimpan lewat form Tambah/Edit Bahan Baku |
| 015 | `migration/015_add_profile_invite_status.sql` | Kolom `status`, `invited_at`, `invited_by`, `invited_email` di `profiles` + sequence & RPC `next_invite_username()` | Alur undangan user baru (status pending/active & username otomatis) tidak tersedia |
| 016 | `migration/016_add_analisa_produk_jadi_file_url.sql` | Kolom `analisa_produk_jadi_file_url` (nullable `text`) di `products` | Slot upload PDF "5. Analisa Produk Jadi" PT Erfi tidak bisa disimpan atau dihapus |
| 017 | `migration/017_atomic_raw_material_variant_ops.sql` | RPC atomik hapus/set-default varian bahan baku, lock baris induk dan jaga minimal satu varian | Hapus/set-default varian bersamaan dapat menghapus varian terakhir atau merusak default |
| 018 | `migration/018_profile_status_cancelling.sql` | Tambah status `cancelling` pada CHECK `profiles.status` | Klaim pembatalan undangan gagal sebelum penghapusan Auth |
| 019 | `migration/019_profile_cancel_claim_ownership.sql` | UUID kepemilikan klaim pembatalan, konsistensi status, index email unik untuk pending/cancelling | Request pembatalan ganda dapat mengambil alih klaim atau membuat undangan email ganda |

> Angka `009` sengaja tidak dipakai (dicadangkan migrasi lain). Migrasi 017–019 dijalankan di staging pada 2026-12-22 melalui Supabase API setelah pre-check. Produksi belum diubah. Nomor migrasi berikutnya adalah **020**.

Status eksekusi (per 2026-12-22): 007 dan 013 dikonfirmasi dijalankan; 017, 018, dan 019 berhasil diterapkan dan diverifikasi di staging untuk PR #148. Produksi belum diubah dan memerlukan persetujuan terpisah. Status historis 001–016 tetap mengikuti catatan di panduan.

---

## 📁 Struktur Proyek

```
dip-automation-system/
├── app/
│   ├── main.py                 # Entrypoint FastAPI: auth, produk, dashboard, admin, samples,
│   │                           #   brands, finished-spec, inci-breakdown, qual-quan, activity log,
│   │                           #   health, presence, ED notifications, COMPANY_INFO, filter Jinja
│   ├── admin_users_routes.py   # Panel manajemen user admin + presence & akun terproteksi
│   ├── brands_routes.py        # Brand & dokumen legal merek
│   ├── company_docs_routes.py  # Dokumen perusahaan (log activity + evidence row_id)
│   ├── config.py               # Settings pydantic (supabase_url/key/service_role, gemini_api_key)
│   ├── csrf_guard.py           # Lapisan kedua anti-CSRF: validasi Origin/Referer (POST/PUT/PATCH/DELETE);
│   │                           #   403 bila cross-origin; Origin: null ditolak; non-browser (tanpa
│   │                           #   Origin & Referer) diizinkan; DIP_ALLOWED_ORIGINS memperluas allowlist
│   ├── dashboard_routes.py     # Dashboard & Sampah/restore produk
│   ├── database.py             # Klien Supabase global (service role, melewati RLS)
│   ├── env_guard.py            # Guard produki implisit G-11 (tolak .env tanpa DIP_APP_ENV)
│   ├── excel_generator.py      # Workbook .xlsx Qual-Quan 3 sheet (openpyxl)
│   ├── bab2_pdf.py             # Komposisi layout PDF Bab II via content stream pypdf
│   ├── efek_samping.py         # Generator laporan NIES per semester (append, locking per produk)
│   ├── dip_documents.py        # Generator Bab I–IV, ZIP Bab II, & preview (butuh login)
│   ├── dip_public.py           # Portal publik /dip/{slug} untuk verifikator BPOM (tanpa login)
│   ├── file_validation.py      # Validasi upload PDF (magic bytes, ukuran)
│   ├── object_store.py         # Abstraksi object storage (Supabase | dual | R2)
│   ├── products_routes.py      # Produk & formula + lampiran & finished-spec
│   ├── presence_routes.py      # Heartbeat presence + notifikasi ED
│   ├── profile_routes.py       # Profil user (display_name, avatar)
│   ├── profile_validation.py   # Validasi display_name
│   ├── raw_materials_routes.py # CRUD bahan baku, batch, varian komposisi, usage badge, download folder ZIP dokumen
│   ├── sample_routes.py        # FSP (Form Pengajuan Sample)
│   ├── profile_routes.py       # Profil user (display_name, avatar)
│   ├── security.py             # assert_same_tenant + helper tenant/role
│   ├── po_routes.py            # Produksi: PO, batch produk, item PO, + halaman analitik PO
│   ├── notes_routes.py         # Notes tim, @mention, token referensi
│   ├── product_attachments_routes.py # Lampiran produk privat non-DIP (bucket product-attachments)
│   ├── staging_guard.py        # Guard fail-closed isolasi staging (DIP_APP_ENV=staging)
│   ├── staging_preflight.py    # Validasi env-efektif untuk mode staging
│   ├── variant_components.py   # Komponen varian komposisi bahan baku
│   ├── zip_utils.py            # Sanitasi nama file/folder arsip ZIP (anti zip-slip)
│   ├── static/
│   │   ├── common.js           # Helper bersama (escapeHtml dsb.)
│   │   ├── theme.css           # Sistem token 4 tema (light / terra / rose / dark)
│   │   ├── sidebar.css         # Layout app, drawer mobile, collapsed mode
│   │   ├── sidebar.js          # Sidebar: collapse, drawer, submenu, tooltip, user menu
│   │   ├── darkmode.js         # Penerapan tema, anti-flash, mode print, keyboard menu
│   │   ├── presence.js         # Heartbeat status online/idle (25 detik)
│   │   ├── po-analytics.js     # Chart.js: 5 grafik Analisis PO + palet per tema
│   │   ├── efek_samping.js     # Helper form NIES
│   │   ├── lampiran.js         # Uploader & daftar lampiran produk (signed URL)
│   │   └── images/             # logo_erfi, logo_heka, kop_erfi, kop_heka, apt, favicon
│   └── templates/              # 18 halaman extend base.html + template PDF/partial tersendiri
├── migration/                  # Toolkit migrasi data (SQL skema di-commit; skrip & data tidak)
├── tests/                      # 37 skrip pure-local di CI (34 test_*.py + 3 verify_*.py), ditambah E2E staging dan verifikasi DB live
├── scripts/                    # Launcher staging (run_staging_8017.py) & util pendukung
├── tools/                      # Util pemeriksaan (kontras tema)
├── requirements.txt            # 15 dependensi, semua dipin exact
├── README.md                   # Dokumen ini
└── panduan_dip_automation_system.md  # Panduan operasional & teknis lengkap
```

Job `quality` menunggu seluruh matriks kompatibilitas. Skrip pure-local berjalan di Ubuntu dengan Python 3.11.18 dan 3.15.3 serta di Windows dengan Python 3.15.3.

Skrip pure-local yang terdaftar di CI (daftar lengkap ada di `.github/workflows/ci.yml`): `test_storage_r2.py`, `test_security_guards.py`, `test_safe_fetch_log_reason.py`, `test_auth_matrix.py`, `test_audit_regressions.py`, `test_dip_public.py`, `test_log_activity_normalize.py`, `test_env_guard.py`, `test_raw_materials.py`, `test_profile_and_display_name.py`, `test_notes_author_resolution.py`, `test_greeting_cache_guard.py`, `test_tenant_guards.py`, `test_bab2_qc_mengetahui.py`, `test_access_log_redaction.py`, `test_auth_profile_fail_closed.py`, `test_csrf_guard.py`, `test_journal_links.py`, `test_pagination_and_ed.py`, `test_greeting_budget.py`, `test_mailer.py`, `test_invite_admin.py`, `test_invite_activation.py`, `test_invite_rate_limit.py`, `test_invite_login_message.py`, `test_batch_coding_pdf.py`, `test_invite_ui.py`, `verify_po_analytics_detail.py`, `verify_product_attachments.py`, `test_flash_cookie.py`, `test_bab3_documents.py`, `test_python_upgrade_prep.py`, `test_lazy_imports_pdf.py`, `test_lazy_import_warmup.py`, `test_request_timing_filter.py`, `test_offload.py`, dan `test_concurrency_guards.py`. Test baru harus ditambahkan ke whitelist `!/tests/nama.py` karena `/tests/*` di-ignore. Skrip `e2e_*.py` memerlukan staging; `verify_audit_db_state.py` memeriksa database dan tetap di luar CI.

#### Menjalankan tes lokal di Windows dengan Python 3.15.3

Gunakan interpreter eksplisit berikut agar tes tidak mengambil Python lain dari PATH:

```powershell
$py315 = '.\venv\runtime315\Scripts\python.exe'
$env:PYTHONPATH = '.'

# Pemeriksaan statis
& $py315 scripts/check_undefined_names.py
& $py315 scripts/check_static_rules.py
& $py315 scripts/check_tests_registered.py

# Tes env guard dijalankan langsung agar deteksi .env tetap diuji apa adanya
& $py315 tests/test_env_guard.py
```

Pada mesin yang memiliki `.env`, skrip tes yang mengimpor `app.*` perlu memakai nilai Supabase dummy dan isolasi guard berikut. Contoh ini menjalankan `test_invite_admin.py`; ganti path skrip untuk tes lain. `DIP_APP_ENV` tetap tidak diset:

```powershell
$env:SUPABASE_URL = 'https://ci.invalid.supabase.co'
$env:SUPABASE_KEY = 'ci-dummy-anon-key'
$env:SUPABASE_SERVICE_ROLE_KEY = 'ci-dummy-service-role-key'
& $py315 -c "import app.env_guard; app.env_guard.find_dotenv_files=lambda: []; import runpy,sys; sys.path.insert(0,'tests'); sys.argv=['tests/test_invite_admin.py']; runpy.run_path('tests/test_invite_admin.py',run_name='__main__')"
```

Jalankan `test_env_guard.py` langsung tanpa monkeypatch agar ia tetap menguji deteksi `.env` yang sebenarnya. Suite E2E `e2e_*.py` memerlukan server staging aktif, kredensial admin staging dari `LOGIN.md`, dan pembersihan fixture; jangan arahkan ke produksi.

> **Arsitektur.** `main.py` menangani routing inti dan menjadi pemanggil semua `register_*_routes`. Fitur yang cukup besar dipisah menjadi modul router terpisah dengan fungsi `register_*_routes(app, ...)`, sehingga `main.py` tidak terus membesar tanpa batas. Semua dependensi antar modul di-*inject* lewat parameter fungsi tersebut, sehingga tidak ada modul yang perlu meng-import `main.py` (circular import). Batas keamanan sengaja terlihat di struktur berkas: `dip_documents.py` berisi generator DIP yang **butuh login**, sedangkan `dip_public.py` berisi portal `/dip/{slug}` yang **tanpa login**.

> **Template.** 18 template mewarisi `base.html` lewat `{% extends %}` dengan 4 block yang tersedia: `html_class`, `title`, `head_extra`, dan `content`. Halaman preview FSP meng-override `html_class` dengan `force-light` supaya tema dipaksa light dan tombol switcher disembunyikan. Template yang berdiri sendiri (login, halaman error publik, Public Hub, dan seluruh template PDF) punya `<head>` sendiri. Struktur internal halaman masih memakai `{% macro %}` — belum ada pustaka komponen.

> **Filter Jinja global** yang terdaftar di `main.py`: `slugify`, `clean_pct`, dan `format_date_dd_mm_yyyy`. ⚠️ Catatan: `notes_routes.py` membuat `Jinja2Templates` sendiri sehingga template Notes **tidak** mewarisi filter kustom tersebut.

---

## 🗄️ Migrasi Data

Folder `migration/` berisi toolkit bermigrasi data historis (spreadsheet → Supabase). **File SQL skema (`*.sql`) di-commit ke git** (lihat `.gitignore`); selain itu `audit_storage.py`, `backfill_r2_urls.py`, dan `verify_r2_readiness.py` juga di-commit karena read-only/audit. Skrip impor/rollback dan data spreadsheet/CSV tetap tidak di-commit karena berisi data operasional perusahaan — salin dan simpan di luar repository bila perlu dipertahankan.

### Konvensi yang dipatuhi seluruh skrip

1. **Read-only secara default.** Skrip hanya menulis ke database bila dijalankan dengan `--execute --yes` secara eksplisit. Tanpa flag itu, `--execute` selalu berhenti dengan pesan error.
2. **Dry-run lebih dulu.** `--dry-run` (default) menulis laporan CSV/JSON ke `migration/_report_rekap/` tanpa menyentuh database.
3. **Penjaga SHA-256.** Bila SHA-256 berkas sumber atau berkas alias berubah sejak dry-run terakhir, skrip **berhenti** sebelum menulis, kecuali diberi `--force-plan-changed`.
4. **Manifest.** Setiap baris yang berhasil ditulis dicatat lengkap dengan `id`-nya ke `manifest_*.json` **sebelum** proceeds ke baris berikutnya.
5. **Rollback berdasarkan manifest.** Skrip `rollback_*.py` membaca manifest dan menghapus hanya baris yang tercatat di dalamnya.

### Skema SQL

| Nomor | File | Fungsi | Dampak bila belum dijalankan |
|---|---|---|---|
| 001 | `001_create_purchase_orders.sql` | Membuat `purchase_orders` + `purchase_order_items`. ⚠️ **Tidak membuat `product_batches`** — tabel itu harus sudah ada | Modul Produksi/PO tidak berfungsi |
| 002 | `002_add_jenis_po.sql` | Kolom `purchase_orders.jenis_po` untuk PO Rework | PO Rework tidak bisa ditandai |
| 003 | `003_activity_log_audit_hardening.sql` | Konteks request & verdict (`outcome`, `source`, `ip_address`, `user_agent`, `route`, `http_method`, `request_id`) + index + constraint pada `activity_logs` | Audit trail tanpa konteks request |
| 004 | `004_create_product_attachments.sql` | Membuat `product_attachments` (lampiran produk privat non-DIP) + view `product_attachment_counts`, RLS aktif & `REVOKE`, `CHECK` ukuran file ≤ 10 MB | Lampiran produk privat tidak bisa disimpan |
| 005 | `005_null_legacy_brand_merk_columns.sql` | Mengosongkan kolom legacy `brands.hak_merk_file_url` / `lisensi_merk_file_url` | Pre-check backfill storage terganggu |
| 006 | `006_create_product_formula_presence.sql` | View `product_formula_presence` (produk yang punya formula) | Checklist Bab II bisa salah tampil "Kosong" |
| 007 | `007_add_public_access_capability.sql` | Menambah `public_access_enabled`, `public_access_token`, `public_access_revoked_at`, `bpom_registered_link` | Portal publik `/dip` gagal (fail-closed → 404) |
| 008 | `008_products_soft_delete_contract.sql` | Kontrak soft delete: kolom, CHECK, index | Produk di Sampah tidak konsisten |
| 010 | `010_replace_product_formula.sql` | Fungsi atomik `replace_product_formula` | Penyimpanan formula Bab 2 gagal |
| 011 | `011_add_profile_display_name_and_avatar.sql` | Kolom `display_name`, `avatar_path`, `avatar_updated_at` di `profiles` + CHECK constraint | Nama tampilan & foto profil tidak tersedia |
| 014 | `014_add_raw_material_journal_link.sql` | Kolom `journal_link` di `raw_materials` (URL http(s) maks 2048) | Form Tambah/Edit Bahan Baku tidak bisa menyimpan link jurnal |
| 015 | `015_add_profile_invite_status.sql` | Kolom `status`, `invited_at`, `invited_by`, `invited_email` di `profiles` + sequence & RPC `next_invite_username()` | Undangan user baru (pending/active) gagal dijalankan |
| 016 | `016_add_analisa_produk_jadi_file_url.sql` | Kolom `analisa_produk_jadi_file_url` (nullable `text`) di `products` | Upload/hapus PDF "5. Analisa Produk Jadi" PT Erfi gagal; nomor berikutnya **017** |

### Skrip migrasi & rollback

| Skrip | Tujuan | Rollback |
|---|---|---|
| `migrate_po.py` | Impor PO & batch produksi dari spreadsheet | — |
| `migrate_po_rekap.py` | Impor **REKAP SOP** 2026 (Jan–Jul): produk, PO, batch, item, produk baru | `rollback_po_rekap.py` |
| `import_po_heka.py` | Impor **header PO PT Heka** (PO tanpa item) | `rollback_po_heka.py` |
| `import_po_heka_batch.py` | Impor **batch PT Heka** dari `CATATAN BATCH HEKA - 2026.xlsx`: mengisi item + batch pada 156 PO header-only | `rollback_po_heka_batch.py` |
| `import_missing_na.py` | Impor produk dari NA yang belum terdaftar | — |
| `update_qty_pcs.py` | Koreksi `qty_pcs` PO | `rollback_qty_pcs.py` |
| `tag_rework_po.py` | Tandai `jenis_po = 'Rework'` | — |
| `fix_po_number.py` | Normalisasi penomoran PO | — |
| `fill_perusahaan.py` | Lengkapi kolom `perusahaan` pada master produk | — |

### Berkas pendukung (override & alias)

| Berkas | Fungsi |
|---|---|
| `na_aliases.csv` | Pemetaan NA salah-ketik → NA master yang benar (7 alias), tiap baris disertai catatan tanggal & alasan persetujuan |
| `name_aliases.csv` | Alias nama produk |
| `overrides.csv` | Override nilai per PO/batch |
| `po_number_allow.csv`, `po_number_fix.csv` | Daftar izinkan & perbaikan nomor PO |
| `po_rework_tag.csv` | Daftar PO Rework |
| `qty_pcs_override.csv` | Override `qty_pcs` |
| `po_heka_item_na.csv`, `po_heka_rework.csv` | Pemetaan NA item & PO rework PT Heka |

### Prinsip pemrosesan yang konsisten

* **Deteksi kolom berbasis header**, bukan posisi tetap. Peta kolom dievaluasi terhadap baris header; bila tidak cocok, skrip **berhenti** alih-alih menebak.
* **Tidak ada tebakan.** Field tanpa sumber ditulis `NULL`. Nilai yang tak bisa dipastikan masuk ke laporan `REVIEW`/`HELD`, tidak pernah ditebak.
* **Normalisasi tanggal dari kode batch.** `tanggal_catatan_batch` dan `tanggal_produksi` diturunkan dari 6 digit awal `no_batch` (`YYMMDD`) bila tersedia — bukan dari kolom Tgl SOP di spreadsheet.
* **Deteksi footer berlapis.** Baris footer dikenali dari isi kolom A maupun kolom F, karena beberapa sheet menaruh label footer di kolom F.
* **Perbaikan-perbaikan otomatis hanya diterima bila ada bukti.** Contoh: kandidat nomor PO hasil normalisasi hanya dipakai bila kandidat itu benar-benar ada di `purchase_orders`.

---

## 📦 Object Storage (Supabase Storage / Cloudflare R2)

Seluruh akses object storage (upload, URL publik, signed URL, hapus) terpusat di `app/object_store.py`. Backend dipilih lewat env `STORAGE_BACKEND` (`supabase` / `dual` / `r2`):

- **`supabase`** (default): hanya Supabase Storage.
- **`dual`**: upload ke **R2 lebih dulu** — bila R2 gagal, upload **gagal (fail-loud)**; lalu ke Supabase (rollback best-effort untuk jalur non-upsert). `public_url` dan `signed_url(s)` memakai Supabase; `remove` menghapus di kedua backend.
- **`r2`**: hanya R2; `public_url` lewat `R2_PUBLIC_BASES`, `signed_url` lewat presigned `get_object`. `remove_from_all_backends` melewati penghapusan Supabase (`skipped=True`) saat `STORAGE_BACKEND=r2` supaya bucket Supabase yang sudah dikosongkan tidak memicu `storage_repair`.

Env R2 yang dibutuhkan (nama saja): `R2_ACCOUNT_ID`, `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY`, `R2_PUBLIC_BASES` (JSON `{bucket: base_url_publik}`), `R2_BUCKET_SUFFIX` (`""` produksi, `-stg` staging). Bucket `product-attachments` privat (hanya presigned, tanpa public base). `STORAGE_BACKEND` sendiri juga wajib.

Backfill URL DB: `migration/backfill_r2_urls.py` (dry-run default, `--precheck`, `--apply`, `--bucket`, `--target r2|supabase`), idempoten. Mode `dual` menulis kembali URL Supabase ke DB, sehingga backfill perlu dijalankan ulang tepat sebelum cutover ke `r2`.

Audit & readiness: `migration/audit_storage.py` (meneruskan `R2_PUBLIC_BASES` ter-normalisasi ke `parse_storage_url`) dan `migration/verify_r2_readiness.py` (read-only; opsi `--env`, `--expect-suffix`, `--origin`, `--json`).

Cutover & rollback tingkat tinggi: sinkronisasi objek dengan `rclone copy` + `rclone check` (bukan `rclone sync`, agar objek R2 yang belum ada di Supabase tidak terhapus) → verifikasi → backfill dry-run → flip env di Render jam sepi → pantau log; rollback = kembalikan env ke `dual` + `backfill --target supabase`; bucket Supabase dipertahankan minimal 4 minggu.


**Akses `r2.dev` dari jaringan kantor (2026-10-29):** Gejala: PDF dari URL publik `pub-*.r2.dev` gagal dimuat di iframe dan di tab baru (Chrome `NET::ERR_CERT_COMMON_NAME_INVALID`) hanya di Wi-Fi kantor, sementara data seluler normal. Penyebab terbukti: **DNS jaringan kantor** membelokkan `*.r2.dev` (bukan file hilang, bukan masalah Cloudflare, bukan dependency). Diagnosis: bandingkan `nslookup <host>` dengan `nslookup <host> 1.1.1.1`, atau pakai DNS 1.1.1.1 di satu perangkat. Perbaikan: ubah DNS di router kantor (atau perangkat) ke 1.1.1.1 atau 8.8.8.8; itu menyelesaikan akses di kantor pada 2026-10-29. Batasan: jaringan lain (mis. verifikator BPOM yang membuka tautan publik DIP) belum teruji dan bisa mengalami hal yang sama. Cloudflare menyatakan `r2.dev` rate-limited dan hanya untuk pengembangan (tanpa cache/WAF), sehingga custom domain pada Cloudflare (domain `*.onrender.com` tidak bisa dipakai karena bukan milik kita) disarankan bila R2 kelak menyajikan file produksi. Status operasional: URL DB produksi berada di Supabase (dikembalikan lewat `backfill_r2_urls.py --target supabase --apply` pada 2026-10-28) dan `STORAGE_BACKEND=dual`, sehingga R2 berfungsi sebagai cadangan tersinkron. Sebelum menjalankan `--target r2 --apply` atau mengubah `STORAGE_BACKEND=r2` di produksi, buktikan dulu bahwa URL `r2.dev` terbuka dari kantor (tanpa DNS manual di perangkat) dan dari jaringan lain, lalu lakukan di luar jam kerja dengan dry-run dan `--precheck` bersih serta rollback siap.

Catatan: Presigned URL SigV4 tidak boleh diberi query tambahan (mis. `?v=`) — tanda tangan jadi tidak valid (403). `app/templates/base.html` mengecualikan URL yang memuat `X-Amz-Signature`, `X-Amz-Algorithm`, atau `token`. Selector cache-buster di `base.html` sudah mencakup pola `.r2.dev/` serta atribut `data-storage-pdf` pada tautan dan iframe PDF storage internal.

---

## 📄 Lisensi & Hak Cipta
© 2026 Coretail DIP Automation System. Hak cipta dilindungi undang-undang.
