"""Penulisan dan penghapusan PDF produk yang aman terhadap request bersamaan.

Latar belakang (temuan review PR #148, P2-3): PDF produk disimpan pada path
TETAP ``products/{product_id}/{suffix}.pdf`` (upload di form edit produk dan
generator Sistem Pengkodean Batch memakai key yang sama). Hapus-file membaca URL
lama, mengosongkan kolom DB TANPA syarat, lalu menghapus objek di path itu.
Bila di antara pembacaan dan penghapusan ada upload/generate baru pada path yang
sama, hapus-file mengosongkan URL baru dan menghapus objek BARU.

Pola yang dipakai (sama dengan jalur efek samping di ``app/efek_samping.py``):

1. Setiap upload/generate memakai path UNIK (``versioned_path``): objek lama dan
   baru tidak pernah berbagi path, sehingga menghapus objek lama tidak bisa
   mengenai objek baru.
2. Kolom URL diubah lewat UPDATE BERSYARAT (``conditional_file_update``):
   hanya berhasil bila nilai kolom masih sama dengan yang dibaca. Konflik
   berarti ada request lain yang menang; kita berhenti tanpa menimpa.
3. Objek storage hanya dihapus SETELAH database tidak lagi menunjuknya
   (``remove_replaced_object``), dan hanya objek internal milik produk itu.

Kompatibel dengan backend ``supabase``, ``dual``, dan ``r2``: path dan URL tetap
dibentuk ``object_store`` (``upload_pdf``/``public_url``), dan URL lama
(path tetap) tetap dikenali ``parse_storage_url`` saat dibersihkan.
"""
from __future__ import annotations

import logging
from uuid import uuid4

from app import object_store

logger = logging.getLogger(__name__)

# Kolom URL PDF produk yang ditulis form edit produk (Bab 1, 3, 4) dan generator
# batch coding. Kolom efek samping punya jalur sendiri di app/efek_samping.py.
PRODUCT_PDF_URL_COLUMNS = frozenset({
    "no_notifikasi_file_url",
    "cara_pembuatan_file_url",
    "sistem_penomoran_batch_file_url",
    "analisa_produk_jadi_file_url",
    "spek_produk_jadi_file_url",
    "spek_pengemas_file_url",
    "laporan_uji_sig_file_url",
    "protokol_stabilitas_file_url",
    "hasil_stabilitas_file_url",
    "laporan_keamanan_file_url",
    "data_klaim_file_url",
    "desain_primer_file_url",
    "desain_sekunder_file_url",
})


def versioned_path(product_id: str, suffix: str) -> str:
    """Path objek unik: ``products/{product_id}/{suffix}_{uuid4().hex}.pdf``."""
    return f"products/{product_id}/{suffix}_{uuid4().hex}.pdf"


def conditional_file_update(supabase, product_id: str, payload: dict, expected: dict) -> bool:
    """UPDATE produk hanya bila setiap kolom di ``expected`` masih bernilai sama.

    ``expected`` memetakan kolom -> nilai yang dibaca sebelumnya (``None`` berarti
    kolom harus NULL). Mengembalikan True bila tepat satu baris diubah. Exception
    DIteruskan: respons yang hilang tidak membuktikan update gagal, jadi pemanggil
    tidak boleh menghapus objek yang baru diunggah saat status belum pasti.
    """
    query = (
        supabase.table("products").update(payload)
        .eq("id", product_id).eq("is_deleted", False)
    )
    for column, old_value in expected.items():
        query = query.is_(column, None) if old_value is None else query.eq(column, old_value)
    return len(query.execute().data or []) == 1


def _owned_object(product_id: str, url) -> tuple[str, str] | None:
    """(bucket, path) bila URL menunjuk objek internal milik produk ini, selain itu None."""
    if not url:
        return None
    bucket, path = object_store.parse_storage_url(str(url).strip())
    prefix = f"products/{product_id}/"
    if not bucket or not path or not path.startswith(prefix):
        return None
    relative = path[len(prefix):]
    if not relative or relative.startswith("/") or "\\" in relative or ".." in relative.split("/"):
        return None
    return bucket, path


def remove_object(supabase, bucket: str, path: str) -> bool:
    """Hapus objek dari semua backend; True bila tidak ada backend yang gagal."""
    try:
        result = object_store.remove_from_all_backends(bucket, path, client=supabase)
        if not object_store.failed_backends(result):
            return True
    except Exception:  # noqa: BLE001
        pass
    logger.warning("Pembersihan objek PDF produk gagal (%s/%s)", bucket, path)
    return False


def remove_unreferenced_object(supabase, bucket: str, path: str, column: str, url: str) -> bool:
    """Hapus objek baru hanya setelah DB membuktikan URL-nya tidak direferensikan.

    Query gagal atau tidak konklusif berarti objek dipertahankan. URL upload
    versi baru unik, tetapi pemeriksaan ini juga menutup kemungkinan referensi
    ditulis oleh request lain sebelum cleanup.
    """
    try:
        rows = (
            supabase.table("products").select("id").eq(column, url).limit(1).execute().data
            or []
        )
    except Exception:  # noqa: BLE001
        logger.warning("Status referensi objek PDF belum bisa diverifikasi (%s)", path)
        return False
    if rows:
        return False
    return remove_object(supabase, bucket, path)


def remove_replaced_object(supabase, product_id: str, old_url, keep_path: str | None = None) -> bool:
    """Hapus objek LAMA setelah database menunjuk objek baru.

    Aman dipanggil berulang (penghapusan idempoten). Objek di luar
    ``products/{product_id}/`` atau yang sama dengan ``keep_path`` dilewati.
    """
    owned = _owned_object(product_id, old_url)
    if owned is None:
        return True
    bucket, path = owned
    if keep_path and path == keep_path:
        return True
    return remove_object(supabase, bucket, path)
