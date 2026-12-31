# Rencana optimasi request varian bahan baku

Status usulan untuk review. Audit mengacu pada [main 188c037](https://github.com/coretail/dip-automation-system/tree/188c037e722bcbaf18c910d46dca97477da727f2). PR ini hanya berisi dokumentasi.

**Rekomendasi** — Hapus prefetch saat membuka halaman edit, pertahankan hasil render server, dan bagikan satu Promise untuk permintaan bahan yang sama. Uji dengan limiter AnyIO tetap 6 token. Pisahkan perubahan backend agar dampaknya dapat diukur sendiri.

## Dasar pengukuran

Render memiliki RAM 512 MiB. Angka berikut berasal dari pengamatan production yang dilaporkan.

| Versi | Token | Peak | GET varian | Error | p95 sukses |
| --- | ---: | ---: | ---: | --- | ---: |
| PR #150 | 40 | 426 MiB | 85 | 25 error/exception | 1,35 dtk |
| PR #154 | 6 | 352 MiB | 239 | 5 exception HTTPX | 1,88 dtk |

PR #154 tidak mengalami OOM atau restart. Pada 31 Desember pukul 14.35–14.37 WIB, 206 request bertepatan dengan kenaikan RSS dari 255 ke 350 MiB. RSS bertahan setelah traffic reda. Korelasi ini belum membuktikan kebocoran memori. Volume, distribusi traffic dan klasifikasi error berbeda, sehingga dampak limiter belum dapat diisolasi.

## Audit alur edit produk

[edit_product_page](../app/products_routes.py#L1173-L1250) mengambil formula, varian dan komponen. [prepare_line_preview](../app/variant_components.py#L92-L156) memilih ID eksplisit yang cocok, lalu default, lalu varian pertama dalam urutan dropdown. Jika query komponen gagal, server mencoba daftar varian saja dan menandai preview tidak tersedia. [Template](../app/templates/edit_product.html#L510-L525) sudah merender opsi, pilihan dan preview.

| Aktivitas | Perilaku saat ini | Rencana |
| --- | --- | --- |
| Buka produk existing, termasuk tab lain | [DOMContentLoaded](../app/templates/edit_product.html#L1158-L1189) menjalankan fetch untuk setiap ID unik sebelum memilih tab | Nol GET varian |
| Render baris server, tambah atau generate baris kosong, ketik pencarian, ubah persen | Tidak ada GET langsung. Perubahan teks dapat mereset ID | Pertahankan, abaikan respons lama setelah reset |
| Pilih bahan | selectRmOption mereset picker dan memanggil loadRowVariants | Ambil saat ID berubah. Pertahankan pilihan valid jika ID tetap |
| Ganti varian existing | updateRowPreviewFromSelect membangun ulang picker jika cache kosong | Ambil komponen bila perlu dan perbarui preview saja |
| Quick-add | Mengisi ID baru lalu memuat varian | Bersihkan pilihan bahan sebelumnya dan muat ID baru |
| Hapus baris atau simpan | Tidak memerlukan GET | Abaikan hasil untuk baris yang sudah hilang |

Set awal mencegah pengulangan ID dalam loop. Tiga puluh ID unik tetap memicu 30 GET tanpa batas eksplisit. [fetchRowVariants](../app/templates/edit_product.html#L1765-L1857) baru mengisi cache setelah JSON diterima, sehingga interaksi selama fetch dapat menggandakan request. Halaman [master bahan](../app/templates/raw_materials.html#L1461-L1486) juga mendefinisikan permintaan tanpa komponen. Pertahankan kontrak itu.

## Tahapan implementasi

### 0. Rekam perilaku awal

Gunakan fixture dan fake Supabase di lingkungan terisolasi. Rekam jumlah GET, opsi terpilih, preview, FormData dan argumen RPC untuk produk kosong, produk dengan 30 ID unik dan produk dengan ID berulang tetapi pilihan berbeda. Gunakan limiter 6 pada baseline dan kandidat.

### 1. PR frontend kecil

Batasi perubahan pada [edit_product.html](../app/templates/edit_product.html) dan tes.

1. Hapus loop prefetchedRmIds. Biarkan opsi dan preview server tetap utuh, termasuk kondisi preview tidak tersedia. Jangan fetch saat membuka tab.
2. Pisahkan pembaruan preview existing dari loadRowVariants untuk bahan baru. Pada perubahan varian, baca pilihan terakhir saat respons diterapkan. Pada bahan baru, nol varian berarti nilai kosong dan komponen legacy, satu berarti otomatis terpilih dengan picker tersembunyi, lebih dari satu berarti tampilkan picker dengan aturan default semula.
3. Di fetchRowVariants, normalisasi ID nonkosong. Periksa rowVariantsCache lalu rowVariantsInFlight. Daftarkan Promise sebelum menunggu jaringan. Bagikan payload tanpa menyimpan pilihan baris di dalamnya. Cache hanya respons sukses dengan struktur valid, termasuk daftar kosong. Bersihkan Promise di finally hanya jika masih milik request tersebut.
4. Naikkan revisi per baris saat pilihan berubah atau reset. Sebelum menerapkan sukses maupun error, cek revisi, ID bahan dan keberadaan baris di DOM. Ini menangani A → B → A. Jangan batalkan request yang masih dibutuhkan baris lain.
5. Tampilkan loading dan retry manual per baris. Kegagalan preview tidak mengubah nilai valid atau menghalangi penyimpanan existing. Untuk bahan baru yang variannya belum diketahui, usulan untuk review adalah menahan submit melalui validateFormulaForm sampai status jelas. Jangan menyamakan kegagalan dengan hasil nol varian. Jika pilihan hilang dari master, tampilkan konflik tanpa menggantinya diam-diam.
6. Pertahankan satu field variant_id yang ikut terkirim per baris, termasuk saat picker tersembunyi. Jangan menonaktifkan field tersebut. [update_product](../app/products_routes.py#L1682-L1705) memasangkan raw_material_id, percentage dan variant_id berdasarkan indeks sebelum replace_product_formula. Satu field hilang dapat menggeser seluruh baris berikutnya.
7. Batasi cache pada halaman aktif. Invalidasi ID setelah mutasi komponen, default, penambahan atau penghapusan varian yang diketahui, termasuk quick-add. Tandai versi lama agar hasilnya tidak mengisi ulang cache. Bila fetch lama aktif, tunggu selesai sebelum meminta versi baru untuk ID yang sama. Bersihkan cache saat pemulihan back-forward cache tanpa mereset form. Untuk edit lintas tab, evaluasi TTL saat interaksi berikutnya. Jangan prefetch ulang seluruh halaman.

Risiko utama adalah jeda preview pertama dan pilihan tertimpa respons lambat. Jika ditemukan regresi pada pilihan atau payload, revert PR frontend. API dan database tetap kompatibel.

### 2. Ukur sebelum menambah kompleksitas

Jika burst masih terlihat, uji antrean maksimum tiga ID aktif per halaman. Deduplikasi sebelum masuk antrean dan lewati pekerjaan tanpa konsumen. Batas per tab tidak membatasi seluruh pengguna. Antrean dapat menambah waktu tunggu.

Alternatif hidrasi cache dari data server menghilangkan fetch pertama tetapi memperbesar HTML dan penggunaan memori browser. Prefetch saat membuka tab hanya memindahkan burst. Tunda endpoint batch, endpoint preview khusus dan cache backend sampai ada bukti manfaat dibanding biaya invalidasi, ukuran payload dan isolasi akses.

### 3. Investigasi backend terpisah

- [list_raw_material_variants](../app/raw_materials_routes.py#L2093-L2134) memproyeksikan ID, nama dan default. Mode include=components mengambil empat atribut komponen semua varian dan menjalankan query legacy hanya jika varian kosong. Ukur ukuran JSON, durasi query dan normalisasi. Preview menampilkan lima komponen, tetapi jumlah total dan urutan tetap dibutuhkan. Periksa juga tumpang tindih komponen langsung dan nested pada query halaman edit sebelum memangkas kolom.
- [get_current_user](../app/main.py#L879-L933) melakukan Auth dan query profil dengan kemungkinan fallback. Satu GET normal dapat memicu 3–4 operasi upstream termasuk query varian dan legacy. Pisahkan timing tiap operasi tanpa melemahkan autentikasi.
- [offload_blocking](../app/offload.py) menjalankan dependency dan handler sinkron melalui threadpool secara berurutan. [Limiter AnyIO](../app/runtime_metrics.py) digunakan bersama operasi lain. Pertahankan 6 token sepanjang perbandingan.
- [Lazy client](../app/database.py) memakai lock saat inisialisasi lalu berbagi client service-role per proses. [Shutdown](../app/main.py#L632-L645) menghentikan metrics, tanpa penutupan eksplisit client pada jalur ini. Periksa ownership pool, subclient Auth/PostgREST, mutasi header atau sesi, protokol aktif dan versi transitif untuk Supabase 2.31.0 serta HTTPX 0.28.1. Reuse HTTPX lintas thread lazim, keamanan wrapper perlu diverifikasi.
- Stack trace production belum diverifikasi. Kelompokkan LocalProtocolError menurut pesan, state protokol, header dan stream. Untuk ReadError periksa penyebab socket, reset upstream dan reuse koneksi idle. Korelasikan request ID, waktu, operasi, antrean token dan RSS tanpa mencatat token atau payload sensitif. Reproduksi dengan mock upstream lambat atau koneksi terputus. Uji satu variabel per eksperimen. Hindari retry massal, global lock atau client per request tanpa bukti.

## Pengujian dan kriteria penerimaan

- **Unit JS** — gunakan fetch terkendali untuk sepuluh pemanggil satu ID, ID berbeda, cache hit, daftar kosong, JSON invalid, 500 lalu retry, invalidasi saat aktif, respons terbalik, A → B → A dan penghapusan baris.
- **Integrasi** — perluas [tes varian](../tests/test_raw_materials.py#L455-L630). Periksa render non-default, default, legacy, fallback preview, escaping, serta kesamaan FormData dan argumen fake RPC sebelum dan setelah perubahan satu baris. Intersep POST agar tidak menulis database.
- **Manual** — buka tab info lalu formula, generate 30 baris, pilih bahan sama di dua baris dengan varian berbeda, quick-add, ubah persen, simulasikan jaringan lambat dan retry. Coba simpan tanpa perubahan dan ketika proses pemuatan masih berjalan.
- **Perbandingan** — ulangi minimal tiga siklus beban dan idle di non-production dengan RAM 512 MiB bila tersedia, worker, fixture, dependensi dan pola aksi sama. Ukur per sesi pengguna. Untuk isolasi backend, bandingkan juga volume dan concurrency endpoint yang sama. Rekam RSS awal, peak dan menit idle 1/5/10/15, thread, active_requests, borrowed_tokens, tasks_waiting, p95 sukses dan waktu preview cache hit/miss. Sampling 30 detik dapat melewatkan peak singkat.

| Kriteria | Target usulan |
| --- | --- |
| Buka halaman, lihat tab, ubah persentase | 0 GET varian |
| ID sama per halaman | 0 duplikat simultan, 0 GET tambahan selama cache valid |
| Sesi edit existing representatif | ≥80% lebih sedikit GET dibanding baseline. Laporkan sesi input bahan baru terpisah |
| Pilihan tersimpan dan pasangan field | 100% akurat, tanpa respons stale atau pergeseran indeks |
| Error per sesi dan per request | Tidak meningkat pada beban sebanding, laporkan jumlah dan denominator, 0 OOM/restart |
| Peak RSS dan latensi | Peak tidak meningkat, pantau tren idle, p95 GET sukses maksimal 10% di atas baseline sebanding bila sampel memadai |

Semua target masih harus diuji. Tidak ada deployment, load test production, perubahan konfigurasi Render atau perubahan database dalam rencana kerja ini.
