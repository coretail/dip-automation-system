"""Route /raw-materials/* (master bahan baku, varian komposisi, batch/ED, dokumen company)."""
from __future__ import annotations

import asyncio
import hashlib
import io
import json
import os
import tempfile
import threading
import zipfile
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal, InvalidOperation
from typing import List
from urllib.parse import quote
from uuid import uuid4

import httpx
from fastapi import Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from httpx import HTTPStatusError
from postgrest.exceptions import APIError
from starlette.background import BackgroundTask

from app.database import supabase
from app.file_validation import validate_pdf_bytes
from app.flash_cookie import clean_visible_text, delete_flash_cookie, get_flash_cookie, set_flash_cookie
from app.journal_link import normalize_journal_link, safe_journal_href
from app.pagination import paginate_all, usage_counts
from app.safe_fetch import fetch_storage_bytes
from app.security import assert_same_tenant
from app import object_store
from app.variant_components import normalize_components, normalize_variants
from app.zip_utils import safe_zip_name
from app.offload import offload_blocking


def _is_deleted_product(embedded):
    """Cek apakah embed relasi produk sudah soft-delete.

    supabase-py bisa mengembalikan embed many-to-one sebagai dict ATAU list,
    jadi keduanya ditangani di sini. Embed yang kosong dianggap tidak terhapus
    (produk tidak punya soft-delete, jadi kasus ini hanya jaga-jaga).
    """
    if isinstance(embedded, list):
        embedded = embedded[0] if embedded else None
    return bool((embedded or {}).get("is_deleted"))


def _cleanup_uploaded_objects(paths: list, bucket: str = "raw-material-docs") -> tuple[bool, list]:
    """Hapus objek storage yang BARU dibuat satu operasi dari semua backend.

    Aman hanya untuk path yang unik per operasi (sufiks uuid4): objek dengan
    path seperti itu dijamin tidak ada sebelum operasi ini, jadi menghapus-nya
    tidak mungkin menimpa file milik batch lain.

    Return (semua_berhasil, daftar_path_yang_gagal).
    """
    failed: list = []
    for path in paths:
        try:
            result = object_store.remove_from_all_backends(bucket, path, client=supabase)
        except Exception as exc:
            print(f"[RAW MATERIALS] Gagal hapus object {path}: {exc}")
            failed.append(path)
            continue
        for backend, backend_result in (result or {}).items():
            if backend_result.get("ok") or backend_result.get("missing"):
                continue
            print(
                f"[RAW MATERIALS] Gagal hapus object {path} di backend {backend}: "
                f"{backend_result.get('error')}"
            )
            failed.append(path)
            break
    return (not failed), failed


class _BatchUpdateAffectedNoRow(Exception):
    """UPDATE batch tidak menyentuh baris mana pun (batch hilang/terhapus)."""


# Label dokumen per kolom URL di raw_material_batches (dipakai untuk pesan
# flash dan audit trail).
DOC_FIELD_LABELS = {
    "coa_file_url": "CoA",
    "halal_batch_file_url": "Halal",
    "qc_report_file_url": "Laporan Pemeriksaan",
}


def _count_url_references(table: str, column: str, url: str, exclude_id: str | None = None) -> tuple[int, str | None]:
    """Hitung baris lain yang masih menunjuk URL objek storage yang sama.

    Dipakai sebelum menghapus file lama: path warisan (mis.
    ``coa/coa_{batch}.pdf``) bisa dipakai lebih dari satu batch, jadi objek
    tidak boleh dihapus selama masih dirujuk baris lain.

    Return (jumlah_referensi, nama_tabel_yang_gagal_cek). Kalau query gagal,
    jumlah = -1 yang berarti TIDAK bisa dibuktikan bebas pakai -> pemanggil
    tidak boleh menghapus objek.
    """
    try:
        # Filter memakai builder resmi library (`.in_`) supaya nilai URL
        # diurai sebagai SATU nilai: `.in_` membungkus nilai yang memuat
        # karakter khusus PostgREST (`,:()`) di dalam tanda kutip, sedangkan
        # `.eq` menempelkan nilai mentah ke string filter.
        query = supabase.table(table).select("id").in_(column, [url])
        if exclude_id:
            query = query.neq("id", exclude_id)
        resp = query.execute()
        return len(resp.data or []), None
    except Exception as exc:
        print(f"[RAW MATERIALS] Gagal cek referensi {table}.{column}: {exc}")
        return -1, f"{table}.{column}"


def _cleanup_replaced_objects(batch_id: str, old_doc_urls: dict, new_doc_urls: dict) -> tuple[list, list]:
    """Hapus objek storage lama yang digantikan, kalau memang tidak dirujuk lagi.

    File lama TIDAK boleh langsung dihapus: path warisan (mis.
    ``coa/coa_{batch}.pdf``) bisa dipakai lebih dari satu batch, bahkan oleh
    baris ``product_batches``. Jadi sebelum dihapus, objek dicek dulu: masih
    ada baris lain yang menunjuk URL yang sama? Kalau ada, file dibiarkan.

    Return (perubahan_untuk_audit, pesan_peringatan_untuk_user).
    """
    changes: list = []
    warnings: list = []
    for column, label in DOC_FIELD_LABELS.items():
        old_url = (old_doc_urls or {}).get(column)
        new_url = (new_doc_urls or {}).get(column)
        if not old_url or not new_url or old_url == new_url:
            continue
        bucket, path = object_store.parse_storage_url(old_url)
        if not bucket or not path:
            print(f"[RAW MATERIALS] URL lama {label} tidak bisa diparse, file tidak dihapus: {old_url}")
            changes.append({
                "field": label,
                "note": "file lama tidak bisa diparse, jadi tidak dihapus dari storage",
            })
            warnings.append(f"File lama {label} tidak bisa diparse, jadi tidak dihapus.")
            continue
        # Objek yang sama bisa ditunjuk dari kolom lain atau tabel lain, jadi
        # SEMUA kombinasi dicek: file lama tidak boleh dihapus selama masih
        # dirujuk baris lain.
        refs, ref_error = _count_url_references(
            "raw_material_batches", column, old_url, exclude_id=batch_id
        )
        if refs <= 0:
            for kolom_lain in DOC_FIELD_LABELS:
                if kolom_lain == column:
                    continue
                refs_lain, err_lain = _count_url_references(
                    "raw_material_batches", kolom_lain, old_url, exclude_id=batch_id
                )
                if refs_lain > 0:
                    refs = refs_lain
                    break
                if err_lain:
                    ref_error = ref_error or err_lain
        if refs <= 0 and column == "coa_file_url":
            # CoA warisan (coa/coa_{batch}.pdf) bisa juga ditunjuk baris
            # product_batches, jadi ikut dicek sebelum dihapus.
            product_refs, product_error = _count_url_references("product_batches", column, old_url)
            if product_refs > 0:
                refs = product_refs
            elif product_error:
                ref_error = ref_error or product_error
        if ref_error:
            changes.append({
                "field": label,
                "note": "referensi file lama tidak bisa dicek, jadi file tidak dihapus dari storage",
            })
            warnings.append(f"Referensi file lama {label} tidak bisa dicek, jadi file tidak dihapus.")
            continue
        if refs > 0:
            changes.append({
                "field": label,
                "note": "file lama masih dipakai batch lain, jadi tidak dihapus dari storage",
            })
            warnings.append(f"File lama {label} masih dipakai batch lain, jadi tidak dihapus.")
            continue
        gagal_hapus = False
        try:
            remove_result = object_store.remove_from_all_backends(bucket, path, client=supabase)
            gagal_hapus = bool(object_store.failed_backends(remove_result))
            if gagal_hapus:
                print(
                    f"[RAW MATERIALS] File lama {label} gagal dihapus di backend: "
                    f"{', '.join(object_store.failed_backends(remove_result))}"
                )
        except Exception as exc:
            gagal_hapus = True
            print(f"[RAW MATERIALS] Gagal hapus file lama {label} ({path}): {exc}")
        if gagal_hapus:
            changes.append({
                "field": label,
                "note": "file lama gagal dihapus dari storage; detail ada di log server",
            })
            warnings.append(
                f"File lama {label} gagal dihapus dari storage - administrator perlu memeriksa storage."
            )
    return changes, warnings


# ---------------------------------------------------------------------------
# Klasifikasi kegagalan tulis ke database
# ---------------------------------------------------------------------------
# Tiga kemungkinan hasil saat menulis ke database:
#   1. Pasti ditolak - server menerima permintaan lalu membalas HTTP error.
#      Tulisan TIDAK terjadi, jadi objek yang baru diunggah aman dihapus.
#   2. Ambigu tapi terkonfirmasi tersimpan - respons database hilang (timeout,
#      koneksi putus), tapi query rekonsiliasi menemukan URL baru di database.
#      Datanya sudah tersimpan, jadi objek DIPERTAHANKAN dan hasilnya sukses.
#   3. Ambigu dan belum pasti - respons hilang dan URL baru tidak ditemukan
#      (atau query rekonsiliasinya sendiri gagal). Objek DIPERTAHANKAN dan
#      path-nya dicatat di activity log untuk rekonsiliasi manual.
KEGAGALAN_PASTI_DITOLAK = "pasti_ditolak"
KEGAGALAN_AMBIGU = "ambigu"

REKONSILIASI_DITEMUKAN = "ditemukan"
REKONSILIASI_TIDAK_DITEMUKAN = "tidak_ditemukan"
REKONSILIASI_GAGAL_CEK = "gagal_cek"


def _status_http_dari_exception(exc: BaseException) -> int | None:
    """Ambil status HTTP dari exception database, kalau ada.

    * ``httpx.HTTPStatusError`` membawa ``response.status_code``.
    * ``postgrest.exceptions.APIError`` dari error PostgREST yang asli punya
      ``code`` berupa string SQLSTATE/PGRST (mis. ``23505``, ``PGRST116``)
      -> bukan status HTTP, jadi dikembalikan ``None``. Tetapi kalau body
      error BUKAN JSON PostgREST (mis. halaman HTML dari gateway/proxy),
      library membuat ``APIError`` generik dengan ``code`` = status HTTP
      (``generate_default_error_message`` di ``postgrest/exceptions.py``).
    """
    if isinstance(exc, HTTPStatusError):
        return getattr(getattr(exc, "response", None), "status_code", None)
    kode = getattr(exc, "code", None)
    if isinstance(kode, int):
        return kode
    if isinstance(kode, str) and len(kode) == 3 and kode.isdigit():
        return int(kode)
    return None


def _klasifikasi_kegagalan_db(exc: BaseException) -> str:
    """Tentukan kegagalan database itu pasti ditolak atau ambigu.

    Dasarnya TIPE exception dan status HTTP, bukan pencocokan teks pesan:

    * ``postgrest.exceptions.APIError`` dilempar client PostgREST ketika
      server membalas HTTP error (lihat ``SyncQueryRequestBuilder.execute``
      di ``postgrest/_sync/request_builder.py``). Server sudah menerima dan
      menolak permintaan, jadi tulisannya tidak terjadi.
    * ``httpx.HTTPStatusError`` = server membalas status HTTP error, bukan
      kegagalan transport, jadi juga pasti ditolak.
    * PENGECUALIAN: status 5xx yang datang dari gateway/proxy (body bukan
      JSON PostgREST, mis. 502/503/504) TIDAK membuktikan tulisan gagal -
      database bisa saja sudah commit sebelum gateway menyerah -> ambigu.
      Error PostgREST asli (``code`` SQLSTATE/PGRST) tetap pasti ditolak
      karena transaksinya di-rollback.
    * ``httpx.HTTPError`` (timeout/connect/read/write/protocol/network) dan
      exception lain = permintaan mungkin sudah diterapkan di server, tapi
      responsnya tidak sampai -> ambigu.
    """
    if isinstance(exc, (APIError, HTTPStatusError)):
        status = _status_http_dari_exception(exc)
        if status is not None and status >= 500:
            return KEGAGALAN_AMBIGU
        return KEGAGALAN_PASTI_DITOLAK
    return KEGAGALAN_AMBIGU


def _rekonsiliasi_url_baru(new_doc_urls: dict) -> tuple[str, str | None]:
    """Cek apakah URL dokumen baru benar-benar sudah tersimpan di database.

    Dipakai HANYA di jalur error, ketika respons database hilang sehingga
    tidak diketahui apakah tulisan sudah diterapkan atau belum.

    Filternya dibangun lewat builder resmi library (``.in_``), bukan string
    PostgREST yang dirangkai tangan: ``postgrest`` membungkus nilai yang
    memuat karakter khusus PostgREST (``,:()``) di dalam tanda kutip,
    sehingga URL tetap diurai sebagai satu nilai utuh.

    Return: (status, id_baris_ditemukan).
    """
    target = [
        (column, (new_doc_urls or {}).get(column))
        for column in DOC_FIELD_LABELS
        if (new_doc_urls or {}).get(column)
    ]
    if not target:
        return REKONSILIASI_TIDAK_DITEMUKAN, None

    for column, url in target:
        # product_batches hanya punya kolom CoA; kolom Halal dan Laporan
        # Pemeriksaan hanya ada di raw_material_batches.
        if column == "coa_file_url":
            tabel = ("raw_material_batches", "product_batches")
        else:
            tabel = ("raw_material_batches",)
        for table in tabel:
            try:
                resp = (
                    supabase.table(table)
                    .select("id")
                    .in_(column, [url])
                    .limit(1)
                    .execute()
                )
            except Exception as exc:
                print(
                    f"[RAW MATERIALS] Gagal cek rekonsiliasi {table}.{column}: {exc}"
                )
                return REKONSILIASI_GAGAL_CEK, None
            if resp.data:
                return REKONSILIASI_DITEMUKAN, (resp.data[0] or {}).get("id")
    return REKONSILIASI_TIDAK_DITEMUKAN, None


def _rekonsiliasi_setelah_gagal(
    new_doc_urls: dict,
    uploaded_paths: list,
    *,
    pesan_tersimpan: str,
    pesan_belum_pasti: str,
) -> dict:
    """Ringkasan hasil rekonsiliasi setelah respons database hilang.

    Return dict berisi:
      - "status"    : "tersimpan" atau "belum_pasti"
      - "entity_id" : id baris yang ditemukan (None kalau belum pasti)
      - "catatan"   : catatan untuk audit trail
      - "pesan"     : pesan flash untuk user
      - "outcome"   : "success" atau "failed"

    Catatan penting: hasil query yang KOSONG bukan bukti pasti gagal -
    request-nya masih mungkin berjalan di server. Karena itu objek yang baru
    diunggah selalu DIPERTAHANKAN di jalur ini, dan path-nya dicatat di
    activity log supaya administrator bisa merekonsiliasi manual.
    """
    status_rek, id_ditemukan = _rekonsiliasi_url_baru(new_doc_urls)
    if status_rek == REKONSILIASI_DITEMUKAN:
        return {
            "status": "tersimpan",
            "entity_id": id_ditemukan,
            "catatan": (
                "respons database tidak diterima, tapi URL baru terverifikasi ada "
                "di database; file yang diunggah dipertahankan"
            ),
            "pesan": pesan_tersimpan,
            "outcome": "success",
        }
    if status_rek == REKONSILIASI_GAGAL_CEK:
        alasan = "query rekonsiliasi juga gagal"
    else:
        alasan = "URL baru belum ditemukan di database"
    daftar_path = ", ".join(uploaded_paths) if uploaded_paths else "-"
    return {
        "status": "belum_pasti",
        "entity_id": None,
        "catatan": (
            f"hasil penyimpanan belum pasti ({alasan}); file yang diunggah "
            f"sengaja dipertahankan untuk rekonsiliasi manual: {daftar_path}"
        ),
        "pesan": pesan_belum_pasti,
        "outcome": "failed",
    }


def _balas_gagal_ambigu(
    log_activity,
    current_user,
    request,
    *,
    action: str,
    entity_type: str,
    entity_id: str | None,
    entity_label: str,
    field_label: str,
    hasil: dict,
    redirect_url: str,
    old_doc_urls: dict | None = None,
    new_doc_urls: dict | None = None,
) -> RedirectResponse:
    """Balas dan catat hasil jalur "gagal ambigu" (respons database hilang).

    Objek yang baru diunggah SELALU dipertahankan di jalur ini: hasil query
    rekonsiliasi yang kosong bukan bukti pasti gagal, karena request-nya masih
    mungkin berjalan di server.

    * Kalau URL baru ditemukan, tulisan memang tersimpan -> operasi dilaporkan
      sukses dan objek lama yang digantikan ikut dibersihkan.
    * Kalau tidak ditemukan (atau query rekonsiliasinya gagal), hasilnya
      dilaporkan belum pasti dan path objek dicatat di audit trail supaya
      administrator bisa merekonsiliasi manual.
    """
    perubahan = [{"field": field_label, "note": hasil["catatan"]}]
    peringatan = ""
    if hasil["outcome"] == "success" and old_doc_urls:
        # Tulisan terbukti tersimpan -> objek lama yang digantikan boleh
        # dibersihkan, sama seperti pada jalur sukses.
        cleanup_changes, cleanup_pesan = _cleanup_replaced_objects(
            entity_id, old_doc_urls, new_doc_urls or {}
        )
        perubahan.extend(cleanup_changes)
        peringatan = " ".join(cleanup_pesan)
    if hasil["outcome"] == "success":
        log_activity(
            current_user, action, entity_type, hasil["entity_id"] or entity_id,
            entity_label, changes=perubahan, request=request, outcome="success",
        )
        response = RedirectResponse(url=redirect_url, status_code=303)
        set_flash_cookie(response, "success_msg", hasil["pesan"])
    else:
        log_activity(
            current_user, action, entity_type, entity_id,
            entity_label, changes=perubahan, request=request, outcome="failed",
        )
        response = RedirectResponse(url=redirect_url, status_code=303)
        set_flash_cookie(response, "error_msg", hasil["pesan"])
    if peringatan:
        set_flash_cookie(response, "warning_msg", peringatan)
    return response


class _NormalizeSpecs:
    @staticmethod
    def normalize(value):
        if isinstance(value, list):
            return value
        if isinstance(value, str):
            try:
                parsed = json.loads(value)
                return parsed if isinstance(parsed, list) else []
            except (TypeError, ValueError):
                return []
        return []

    @staticmethod
    def has_value(item):
        return isinstance(item, dict) and bool((item.get("value") or "").strip())


def _kc_results_from_batch(batch) -> list:
    return _NormalizeSpecs.normalize((batch or {}).get("qc_results"))


def _safe_zip_name(name: str, max_len: int | None = None) -> str:
    """Sanitasi nama file/folder ZIP tanpa circular import dengan dip_documents."""
    return safe_zip_name(name, max_len=max_len)


def _is_soft_deleted_row(row: dict | None) -> bool:
    """Cek defensif apakah baris ditandai soft-delete (deleted_at / is_deleted)."""
    if not isinstance(row, dict):
        return False
    return row.get("deleted_at") is not None or bool(row.get("is_deleted"))


@dataclass
class RawMaterialDocSources:
    """Sumber dokumen dan fallback manual satu bahan baku untuk satu perusahaan."""

    material: dict
    perusahaan: str
    spec_sheet_url: str | None
    spec_params: list
    spec_text_ok: bool
    msds_url: str | None
    batch: dict | None
    qc_report_url: str | None
    qc_results: list
    qc_text_ok: bool
    coa_url: str | None
    halal_url: str | None

    @property
    def has_any_source(self) -> bool:
        return bool(
            self.spec_sheet_url
            or self.spec_text_ok
            or self.qc_report_url
            or self.qc_text_ok
            or self.coa_url
            or self.halal_url
            or self.msds_url
        )

    def to_status_dict(self) -> dict:
        return {
            "spec_ok": bool(self.spec_text_ok or self.spec_sheet_url),
            "spec_text_ok": self.spec_text_ok,
            "spec_sheet_url": self.spec_sheet_url,
            "msds_url": self.msds_url,
            "coa_url": self.coa_url,
            "halal_url": self.halal_url,
            "qc_report_url": self.qc_report_url,
            "qc_ok": bool(self.qc_text_ok or self.qc_report_url),
            "qc_text_ok": self.qc_text_ok,
            "has_batch": self.batch is not None,
            "batch_id": self.batch.get("id") if self.batch else None,
        }


def _build_latest_batch_map(batches_data: list[dict]) -> dict[tuple, dict]:
    """Bangun peta batch terbaru per (raw_material_id, perusahaan), lewati batch lab & soft-delete."""
    active_batches = [b for b in (batches_data or []) if not _is_soft_deleted_row(b)]
    sorted_batches = sorted(active_batches, key=lambda b: b.get("created_at") or "", reverse=True)
    latest_batch_map: dict[tuple, dict] = {}
    for batch in sorted_batches:
        if batch.get("kesimpulan") == "lab":
            continue
        key = (batch.get("raw_material_id"), batch.get("perusahaan"))
        if key not in latest_batch_map:
            latest_batch_map[key] = batch
    return latest_batch_map


def _build_doc_sources_for_company(
    rm: dict,
    company: str,
    latest_batch_map: dict[tuple, dict],
    company_docs: dict[str, dict] | None = None,
) -> RawMaterialDocSources:
    """Bangun struktur sumber dokumen 5 kolom untuk satu bahan baku dan satu perusahaan."""
    if company_docs is None:
        company_docs = {
            d["perusahaan"]: d
            for d in (rm.get("raw_material_company_docs") or [])
            if isinstance(d, dict) and d.get("perusahaan")
        }
    doc = company_docs.get(company, {})
    spec_params = _NormalizeSpecs.normalize(doc.get("spec_parameters"))
    spec_text_filled = any(_NormalizeSpecs.has_value(item) for item in spec_params)
    spec_sheet_url = doc.get("spec_sheet_file_url")
    msds_url = doc.get("msds_file_url")

    batch = latest_batch_map.get((rm.get("id"), company))
    qc_results = _kc_results_from_batch(batch)
    qc_text_filled = any(_NormalizeSpecs.has_value(item) for item in qc_results)
    qc_report_url = batch.get("qc_report_file_url") if batch else None
    coa_url = batch.get("coa_file_url") if batch else None
    halal_url = batch.get("halal_batch_file_url") if batch else None

    return RawMaterialDocSources(
        material=rm,
        perusahaan=company,
        spec_sheet_url=spec_sheet_url,
        spec_params=spec_params,
        spec_text_ok=bool(spec_text_filled),
        msds_url=msds_url,
        batch=batch,
        qc_report_url=qc_report_url,
        qc_results=qc_results,
        qc_text_ok=bool(qc_text_filled),
        coa_url=coa_url,
        halal_url=halal_url,
    )


def _fetch_raw_materials_with_batches(
    supabase_client,
    *,
    batch_fallback_empty: bool = False,
) -> tuple[list[dict], list[dict]]:
    """Ambil raw_materials + relasi dan raw_material_batches aktif dari DB."""
    rm_resp = (
        supabase_client.table("raw_materials")
        .select(
            "*, raw_material_components(*), "
            "raw_material_composition_variants(*, raw_material_components(*)), "
            "raw_material_company_docs(*)"
        )
        .order("nama_dagang")
        .execute()
    )
    materials = [rm for rm in (rm_resp.data or []) if not _is_soft_deleted_row(rm)]

    try:
        query_batches = (
            supabase_client.table("raw_material_batches")
            .select("""
                *,
                raw_materials (
                    nama_dagang,
                    produsen,
                    raw_material_composition_variants (
                        is_default,
                        raw_material_components (
                            inci_name,
                            cas_number
                        )
                    ),
                    raw_material_company_docs (
                        perusahaan,
                        msds_file_url
                    )
                )
            """)
            .order("created_at", desc=True)
            .execute()
        )
        batches_data = [b for b in (query_batches.data or []) if not _is_soft_deleted_row(b)]
    except Exception as exc:
        if not batch_fallback_empty:
            raise
        print(f"Gagal ambil data batches: {exc}")
        batches_data = []

    return materials, batches_data


def collect_raw_material_doc_sources(
    perusahaan: str,
    *,
    raw_material_id: str | None = None,
    supabase_client=None,
) -> list[RawMaterialDocSources]:
    """Kumpulkan sumber dokumen per perusahaan tanpa mengambil berkas dari jaringan.

    ``raw_material_id`` membatasi hasil ke satu bahan baku, misalnya untuk
    endpoint unduh dokumen per bahan baku. Tanpa filter, perilaku matriks tetap
    mengembalikan semua bahan baku aktif.
    """
    client = supabase_client or supabase
    materials, batches_data = _fetch_raw_materials_with_batches(client, batch_fallback_empty=False)
    if raw_material_id is not None:
        materials = [rm for rm in materials if str(rm.get("id")) == str(raw_material_id)]
    latest_batch_map = _build_latest_batch_map(batches_data)
    return [_build_doc_sources_for_company(rm, perusahaan, latest_batch_map) for rm in materials]


def _apply_company_doc_specs(rm: dict) -> dict:
    """Salin spec_parameters dari raw_material_company_docs ke rm.

    Kontrak `masterRawMaterials` di raw_materials.html: `rm["spec_parameters"]`
    selalu berupa list (string JSON dinormalisasi). Tanpa ini modal `+ Batch`
    tidak menemukan spesifikasi master data dan menampilkan peringatan, walau
    Spesifikasi (manual) sudah terisi per perusahaan.
    """
    company_docs = rm.get("raw_material_company_docs") or []
    doc_by_company = {doc.get("perusahaan"): doc for doc in company_docs if isinstance(doc, dict)}

    for company in ("PT Erfi", "PT Heka"):
        doc = doc_by_company.get(company) or {}
        rm[f"spec_parameters_{'erfi' if company == 'PT Erfi' else 'heka'}"] = _NormalizeSpecs.normalize(
            doc.get("spec_parameters")
        )
        rm[f"spec_sheet_file_url_{'erfi' if company == 'PT Erfi' else 'heka'}"] = doc.get("spec_sheet_file_url")
        rm[f"msds_file_url_{'erfi' if company == 'PT Erfi' else 'heka'}"] = doc.get("msds_file_url")

    rm["spec_parameters"] = rm.get("spec_parameters_erfi") or rm.get("spec_parameters_heka") or []
    rm["spec_sheet_file_url"] = rm.get("spec_sheet_file_url_erfi")
    rm["msds_file_url"] = rm.get("msds_file_url_erfi")
    return rm


VALID_RM_ZIP_COMPANIES = ("PT Erfi", "PT Heka")
RM_DOCS_ZIP_LIMIT = "3/minute"
RM_SINGLE_DOC_ZIP_LIMIT = "10/minute"
_ZIP_FETCH_CONCURRENCY = 6
_ZIP_CHUNK_SIZE = 4
_RM_ZIP_BUILD_LOCK = threading.Lock()


def _unique_material_folder_name(material: dict, idx: int, used_names: set[str]) -> str:
    """Bangun nama subfolder unik per bahan baku: {kode} {nama} dengan batas panjang aman Windows."""
    raw_kode = str(material.get("kode_bahan_baku") or "").strip()
    kode = _safe_zip_name(raw_kode, max_len=24) if raw_kode else f"{idx:02d}"
    nama = _safe_zip_name(str(material.get("nama_dagang") or "").strip(), max_len=60)
    base_name = _safe_zip_name(f"{kode} {nama}", max_len=85)
    candidate = base_name
    suffix = 2
    while candidate.lower() in used_names:
        candidate = f"{base_name} {suffix}"
        suffix += 1
    used_names.add(candidate.lower())
    return candidate


def _remove_temp_file(path: str) -> None:
    """Hapus file temp ZIP secara aman setelah streaming selesai."""
    try:
        os.unlink(path)
    except OSError:
        pass


def _make_rm_zip_rate_limit_key(limiter):
    """key_func rate limit per user (hash cookie sesi) dengan fallback IP klien."""
    def _key(request: Request) -> str:
        try:
            token = request.cookies.get("access_token") if request else None
            if token:
                digest = hashlib.sha256(token.encode("utf-8", errors="ignore")).hexdigest()[:16]
                return f"rm-zip-user:{digest}"
        except Exception:
            pass
        try:
            if limiter is not None and getattr(limiter, "_key_func", None) is not None:
                return f"rm-zip-ip:{limiter._key_func(request)}"
        except Exception:
            pass
        client_host = getattr(getattr(request, "client", None), "host", None) or "-"
        return f"rm-zip-ip:{client_host}"

    return _key


async def _build_raw_material_docs_zip_file(
    perusahaan: str,
    active_sources: list[RawMaterialDocSources],
    templates,
    resolve_variant_components,
) -> str:
    """Bangun arsip ZIP dokumen bahan baku ke temp file (ZIP_STORED) tanpa menahan seluruh ZIP di RAM."""
    from app.bab2_pdf import inci_text, render_manual_qc_pdf, render_manual_spec_pdf

    fd, tmp_path = tempfile.mkstemp(prefix="rm_docs_", suffix=".zip")
    os.close(fd)

    root_folder = _safe_zip_name(f"Dokumen Bahan Baku - {perusahaan}")
    used_folders: set[str] = set()
    plan_items = [
        (src, _unique_material_folder_name(src.material, idx, used_folders))
        for idx, src in enumerate(active_sources, start=1)
    ]

    sem = asyncio.Semaphore(_ZIP_FETCH_CONCURRENCY)

    async def _bounded_fetch(client: httpx.AsyncClient, url: str | None, label: str) -> bytes | None:
        if not url:
            return None
        async with sem:
            try:
                return await fetch_storage_bytes(client, url, label=label, timeout=30)
            except Exception as exc:
                print(f"[RM ZIP] Gagal unduh {label}: {exc}")
                return None

    def _render_and_write_chunk(
        zip_mode: str,
        chunk_entries: list[tuple[RawMaterialDocSources, str, tuple[bytes | None, ...]]],
    ) -> None:
        with zipfile.ZipFile(tmp_path, zip_mode, compression=zipfile.ZIP_STORED) as zf:
            for src, folder_name, fetched in chunk_entries:
                nama_bahan = src.material.get("nama_dagang") or folder_name
                spec_bytes, qc_bytes, coa_bytes, halal_bytes, msds_bytes = fetched

                if spec_bytes is None and src.spec_text_ok:
                    filled = [item for item in src.spec_params if _NormalizeSpecs.has_value(item)]
                    if filled:
                        rm_with_inci = {
                            **src.material,
                            "inci_text": inci_text(resolve_variant_components, src.material, None),
                        }
                        try:
                            spec_bytes = render_manual_spec_pdf(
                                templates, rm_with_inci, filled, perusahaan=perusahaan
                            )
                        except Exception as exc:
                            print(f"[RM ZIP] Gagal render fallback Spek {nama_bahan}: {exc}")
                            spec_bytes = None

                if qc_bytes is None and src.qc_text_ok and src.batch:
                    batch_row = {**src.batch, "qc_results": src.qc_results}
                    mat_ctx = {
                        "nama_dagang": src.material.get("nama_dagang"),
                        "spec_parameters": src.spec_params,
                    }
                    try:
                        qc_bytes = render_manual_qc_pdf(templates, batch_row, material=mat_ctx)
                    except Exception as exc:
                        print(f"[RM ZIP] Gagal render fallback CPBB {nama_bahan}: {exc}")
                        qc_bytes = None

                prefix = f"{root_folder}/{folder_name}"
                missing: list[str] = []

                if spec_bytes:
                    zf.writestr(f"{prefix}/1 Spesifikasi Bahan Baku.pdf", spec_bytes)
                else:
                    missing.append("Spesifikasi")

                if qc_bytes:
                    zf.writestr(f"{prefix}/2 Catatan Pemeriksaan Bahan Baku.pdf", qc_bytes)
                else:
                    missing.append("Catatan Pemeriksaan")

                if coa_bytes:
                    zf.writestr(f"{prefix}/3 CoA.pdf", coa_bytes)
                else:
                    missing.append("CoA")

                if halal_bytes:
                    zf.writestr(f"{prefix}/4 Sertifikat Halal.pdf", halal_bytes)
                else:
                    missing.append("Sertifikat Halal")

                if msds_bytes:
                    zf.writestr(f"{prefix}/5 MSDS.pdf", msds_bytes)
                else:
                    missing.append("MSDS")

                if missing:
                    note = (
                        "Dokumen berikut belum tersedia/gagal diunduh untuk bahan baku ini:\n- "
                        + "\n- ".join(missing)
                    )
                    zf.writestr(f"{prefix}/PERHATIAN.txt", note)

    try:
        async with httpx.AsyncClient() as client:
            for offset in range(0, len(plan_items), _ZIP_CHUNK_SIZE):
                chunk = plan_items[offset : offset + _ZIP_CHUNK_SIZE]
                fetch_tasks = []
                for src, folder_name in chunk:
                    nama = src.material.get("nama_dagang") or folder_name
                    fetch_tasks.append(
                        asyncio.gather(
                            _bounded_fetch(client, src.spec_sheet_url, f"Spek {nama} ({perusahaan})"),
                            _bounded_fetch(client, src.qc_report_url, f"CPBB {nama} ({perusahaan})"),
                            _bounded_fetch(client, src.coa_url, f"CoA {nama} ({perusahaan})"),
                            _bounded_fetch(client, src.halal_url, f"Halal {nama} ({perusahaan})"),
                            _bounded_fetch(client, src.msds_url, f"MSDS {nama} ({perusahaan})"),
                        )
                    )
                chunk_results = await asyncio.gather(*fetch_tasks)
                chunk_entries = [
                    (src, folder_name, tuple(docs))
                    for (src, folder_name), docs in zip(chunk, chunk_results)
                ]
                zip_mode = "w" if offset == 0 else "a"
                await run_in_threadpool(_render_and_write_chunk, zip_mode, chunk_entries)
        return tmp_path
    except Exception:
        _remove_temp_file(tmp_path)
        raise


async def _build_single_raw_material_doc_zip(
    source: RawMaterialDocSources,
    templates,
    resolve_variant_components,
) -> bytes:
    """Bangun ZIP datar berisi maksimal lima PDF untuk satu bahan baku."""
    from app.bab2_pdf import inci_text, render_manual_qc_pdf, render_manual_spec_pdf

    semaphore = asyncio.Semaphore(5)

    async def _fetch(client: httpx.AsyncClient, url: str | None, label: str) -> bytes | None:
        if not url:
            return None
        async with semaphore:
            try:
                return await fetch_storage_bytes(client, url, label=label, timeout=30)
            except Exception as exc:
                print(f"[RM ZIP] Gagal unduh {label}: {type(exc).__name__}")
                return None

    material_name = source.material.get("nama_dagang") or "bahan baku"
    labels = ("Spesifikasi", "Catatan Pemeriksaan", "CoA", "Sertifikat Halal", "MSDS")
    urls = (
        source.spec_sheet_url,
        source.qc_report_url,
        source.coa_url,
        source.halal_url,
        source.msds_url,
    )

    async with httpx.AsyncClient() as client:
        fetched = await asyncio.gather(*(
            _fetch(client, url, f"{label} {material_name} ({source.perusahaan})")
            for label, url in zip(labels, urls)
        ))

    spec_bytes, qc_bytes, coa_bytes, halal_bytes, msds_bytes = fetched
    if not spec_bytes and source.spec_text_ok:
        filled_specs = [item for item in source.spec_params if _NormalizeSpecs.has_value(item)]
        if filled_specs:
            try:
                material = {
                    **source.material,
                    "inci_text": inci_text(resolve_variant_components, source.material, None),
                }
                spec_bytes = await run_in_threadpool(
                    render_manual_spec_pdf,
                    templates,
                    material,
                    filled_specs,
                    perusahaan=source.perusahaan,
                )
            except Exception as exc:
                print(f"[RM ZIP] Gagal render fallback Spesifikasi: {type(exc).__name__}")

    if not qc_bytes and source.qc_text_ok and source.batch:
        try:
            batch = {**source.batch, "qc_results": source.qc_results}
            material = {
                "nama_dagang": material_name,
                "spec_parameters": source.spec_params,
            }
            qc_bytes = await run_in_threadpool(
                render_manual_qc_pdf,
                templates,
                batch,
                material=material,
            )
        except Exception as exc:
            print(f"[RM ZIP] Gagal render fallback Catatan Pemeriksaan: {type(exc).__name__}")

    documents = (
        ("1 Spesifikasi Bahan Baku.pdf", spec_bytes, "Spesifikasi"),
        ("2 Catatan Pemeriksaan Bahan Baku.pdf", qc_bytes, "Catatan Pemeriksaan"),
        ("3 CoA.pdf", coa_bytes, "CoA"),
        ("4 Sertifikat Halal.pdf", halal_bytes, "Sertifikat Halal"),
        ("5 MSDS.pdf", msds_bytes, "MSDS"),
    )
    missing = [label for _filename, data, label in documents if not data]
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_STORED) as archive:
        for filename, data, _label in documents:
            if data:
                archive.writestr(filename, data)
        if missing:
            archive.writestr(
                "PERHATIAN.txt",
                "Dokumen berikut belum tersedia atau gagal diunduh:\n- " + "\n- ".join(missing),
            )
    return buffer.getvalue()


def register_raw_materials_routes(
    app,
    get_current_user,
    log_activity,
    templates,
    compute_status_na,
    _resolve_variant_components,
    _ensure_default_variant,
    _flag_bahan_aktif,
    _build_diff_changes,
    _parse_storage_url,
    _upload_msds_and_upsert_company_doc,
    limiter=None,
):
    """Attach semua route /raw-materials/* ke FastAPI app (avoids circular imports)."""

    _zip_limit = (
        limiter.limit(RM_DOCS_ZIP_LIMIT, key_func=_make_rm_zip_rate_limit_key(limiter))
        if limiter is not None
        else (lambda fn: fn)
    )
    _single_zip_limit = (
        limiter.limit(RM_SINGLE_DOC_ZIP_LIMIT, key_func=_make_rm_zip_rate_limit_key(limiter))
        if limiter is not None
        else (lambda fn: fn)
    )

    @app.get("/raw-materials/{raw_material_id}/documents/download-zip")
    @_single_zip_limit
    async def download_raw_material_document_zip(
        raw_material_id: str,
        request: Request,
        perusahaan: str = "",
        current_user: dict = Depends(get_current_user),
    ):
        company = (perusahaan or "").strip()
        if company not in VALID_RM_ZIP_COMPANIES:
            raise HTTPException(
                status_code=400,
                detail="Parameter perusahaan harus 'PT Erfi' atau 'PT Heka'.",
            )

        if not assert_same_tenant(current_user, {"perusahaan": company}):
            log_activity(
                current_user,
                "download_zip",
                "raw_material_documents",
                raw_material_id,
                f"Download dokumen bahan baku ({company})",
                changes=[{"field": "perusahaan", "note": "ditolak: bukan milik perusahaan"}],
                request=request,
                outcome="rejected",
            )
            raise HTTPException(
                status_code=403,
                detail="Akses ditolak! Anda tidak memiliki akses ke dokumen perusahaan ini.",
            )

        try:
            sources = collect_raw_material_doc_sources(company, raw_material_id=raw_material_id)
            if not sources:
                raise HTTPException(status_code=404, detail="Bahan baku tidak ditemukan.")
            source = sources[0]
            if not source.has_any_source:
                raise HTTPException(
                    status_code=404,
                    detail=f"Belum ada dokumen untuk bahan baku ini pada {company}.",
                )
            zip_bytes = await _build_single_raw_material_doc_zip(
                source,
                templates,
                _resolve_variant_components,
            )
        except HTTPException:
            raise
        except Exception as exc:
            print(f"[RM ZIP] Gagal membangun ZIP satu bahan baku: {type(exc).__name__}")
            log_activity(
                current_user,
                "download_zip",
                "raw_material_documents",
                raw_material_id,
                f"Download dokumen bahan baku ({company})",
                changes=[{"field": "zip", "note": f"gagal: {type(exc).__name__}"}],
                request=request,
                outcome="failed",
            )
            raise HTTPException(
                status_code=500,
                detail="Gagal menyiapkan ZIP dokumen bahan baku. Silakan coba lagi.",
            )

        material_name = source.material.get("nama_dagang") or "Bahan Baku"
        filename = f"{_safe_zip_name(material_name, max_len=120)} - {_safe_zip_name(company)}.zip"
        ascii_filename = filename.encode("ascii", "ignore").decode("ascii") or "Dokumen Bahan Baku.zip"
        log_activity(
            current_user,
            "download_zip",
            "raw_material_documents",
            raw_material_id,
            f"Download dokumen bahan baku {material_name} ({company})",
            request=request,
            outcome="success",
        )
        return Response(
            content=zip_bytes,
            media_type="application/zip",
            headers={
                "Content-Disposition": (
                    f'attachment; filename="{ascii_filename}"; '
                    f"filename*=UTF-8''{quote(filename)}"
                ),
                "Cache-Control": "no-store",
            },
        )

    @app.get("/raw-materials/documents/download-zip")
    @_zip_limit
    async def download_raw_material_documents_zip(
        request: Request,
        perusahaan: str = "",
        current_user: dict = Depends(get_current_user),
    ):
        """Unduh seluruh dokumen bahan baku (5 kolom matriks) untuk satu perusahaan sebagai ZIP."""
        company = (perusahaan or "").strip()
        if company not in VALID_RM_ZIP_COMPANIES:
            raise HTTPException(
                status_code=400,
                detail="Parameter perusahaan harus 'PT Erfi' atau 'PT Heka'.",
            )

        if not assert_same_tenant(current_user, {"perusahaan": company}):
            log_activity(
                current_user,
                "download_zip",
                "raw_material_documents",
                None,
                f"Download folder dokumen bahan baku ({company})",
                changes=[{"field": "perusahaan", "note": "ditolak: bukan milik perusahaan"}],
                request=request,
                outcome="rejected",
            )
            raise HTTPException(
                status_code=403,
                detail="Akses ditolak! Anda tidak memiliki akses ke dokumen perusahaan ini.",
            )

        if not _RM_ZIP_BUILD_LOCK.acquire(blocking=False):
            raise HTTPException(
                status_code=429,
                detail="Download sedang diproses, coba lagi sebentar.",
            )

        try:
            sources = collect_raw_material_doc_sources(company)
            active_sources = [s for s in sources if s.has_any_source]
            if not active_sources:
                raise HTTPException(
                    status_code=404,
                    detail=f"Belum ada dokumen bahan baku untuk {company}.",
                )

            tmp_path = await _build_raw_material_docs_zip_file(
                company,
                active_sources,
                templates,
                _resolve_variant_components,
            )
        except HTTPException:
            raise
        except Exception as exc:
            print(f"[RM ZIP] Gagal membangun ZIP dokumen bahan baku ({company}): {exc}")
            log_activity(
                current_user,
                "download_zip",
                "raw_material_documents",
                None,
                f"Download folder dokumen bahan baku ({company})",
                changes=[{"field": "zip", "note": f"gagal: {type(exc).__name__}"}],
                request=request,
                outcome="failed",
            )
            raise HTTPException(
                status_code=500,
                detail="Gagal menyiapkan folder dokumen bahan baku. Silakan coba lagi.",
            )
        finally:
            _RM_ZIP_BUILD_LOCK.release()

        log_activity(
            current_user,
            "download_zip",
            "raw_material_documents",
            None,
            f"Download folder dokumen bahan baku ({company})",
            request=request,
            outcome="success",
        )

        filename = f"Dokumen Bahan Baku - {company}.zip"
        ascii_filename = filename.encode("ascii", "ignore").decode("ascii") or "Dokumen Bahan Baku.zip"
        return FileResponse(
            path=tmp_path,
            media_type="application/zip",
            headers={
                "Content-Disposition": (
                    f'attachment; filename="{ascii_filename}"; '
                    f"filename*=UTF-8''{quote(filename)}"
                ),
                "Cache-Control": "no-store",
            },
            background=BackgroundTask(_remove_temp_file, tmp_path),
        )

    @app.get("/raw-materials", response_class=HTMLResponse)
    @offload_blocking
    def raw_materials_page(request: Request, current_user: dict = Depends(get_current_user)):
        materials_data, batches_data = _fetch_raw_materials_with_batches(
            supabase, batch_fallback_empty=True
        )

        # Tampilan ringkas pakai komponen varian default; struktur variants penuh
        # tetap dibawa buat modal edit (masterRawMaterials di raw_materials.html).
        for rm in materials_data:
            rm["raw_material_components"] = _resolve_variant_components(rm, None)
            _apply_company_doc_specs(rm)
            # Href jurnal untuk badge "Jurnal" di tabel: nilai tidak valid -> None
            # (template hanya menampilkan badge kalau ada href). TIDAK lewatkan
            # rm.journal_link mentah ke template.
            rm["journal_href"] = safe_journal_href(rm.get("journal_link"))

        success_msg = get_flash_cookie(request, "success_msg") or request.query_params.get("success")
        error_msg = get_flash_cookie(request, "error_msg") or request.query_params.get("error")

        # CAS di kartu batch cukup dari varian default (tampilan ringkas,
        # bukan per-produk-spesifik di context ini). Flatten biar kontrak
        # data b.raw_materials.raw_material_components tetap sama.
        for b in batches_data:
            rm_nested = b.get("raw_materials")
            if isinstance(rm_nested, list) and rm_nested:
                rm_nested = rm_nested[0]
            if isinstance(rm_nested, dict):
                rm_nested["raw_material_components"] = _resolve_variant_components(rm_nested, None)

        # ===== PRE-COMPUTE ED CRITICAL BATCHES FOR NOTIFICATION BADGE =====
        from datetime import datetime
        from zoneinfo import ZoneInfo
        WIB = ZoneInfo("Asia/Jakarta")
        today = datetime.now(WIB).date()
        warning_date = today + timedelta(days=180)

        ed_critical_count = 0
        ed_critical_batches_for_tab = []  # Filtered for ED tab (days_remaining <= 180)

        for b in batches_data:
            tanggal_ed = b.get("tanggal_ed")
            status_ed = b.get("status_ed") or "Active"

            if not tanggal_ed or status_ed == "Dimusnahkan":
                continue

            try:
                if isinstance(tanggal_ed, str):
                    ed_date = datetime.strptime(tanggal_ed[:10], "%Y-%m-%d").date()
                else:
                    ed_date = tanggal_ed
            except Exception:
                continue

            days_remaining = (ed_date - today).days

            # Count for notification badge (critical: <= 180 days or expired)
            if days_remaining <= 180:
                ed_critical_count += 1

                # Add to ED tab filtered list
                # Auto-update status for display
                display_status = status_ed
                if days_remaining <= 0 and status_ed == "Active":
                    display_status = "Expired"
                elif days_remaining <= 180 and status_ed == "Active":
                    display_status = "Kritis (<= 180 hari)"

                ed_critical_batches_for_tab.append({
                    **b,
                    "computed_days_remaining": days_remaining,
                    "computed_status_ed": display_status
                })

        # Sort ED tab batches by days_remaining (expired first, then closest to expiry)
        ed_critical_batches_for_tab.sort(key=lambda x: x["computed_days_remaining"])

        latest_batch_map = _build_latest_batch_map(batches_data)

        # Pre-map all batch numbers to raw_material_id for searching in frontend Master Tab
        rm_batch_nums = {}
        for b in batches_data:
            rm_id = b.get("raw_material_id")
            bn = b.get("no_batch")
            if rm_id and bn:
                if rm_id not in rm_batch_nums:
                    rm_batch_nums[rm_id] = set()
                rm_batch_nums[rm_id].add(str(bn).strip())

        # Compute has_lab_batch for badge display in Master tab
        lab_material_ids = {b.get("raw_material_id") for b in batches_data if b.get("kesimpulan") == "lab"}

        doc_status = {}
        for rm in materials_data:
            rm_id = rm["id"]
            # Add all batch numbers as a space-separated string for frontend search
            rm["all_batch_numbers"] = " ".join(rm_batch_nums.get(rm_id, []))
            rm["has_lab_batch"] = rm_id in lab_material_ids

            company_docs = {
                d["perusahaan"]: d
                for d in (rm.get("raw_material_company_docs") or [])
                if isinstance(d, dict) and d.get("perusahaan")
            }
            status_per_company = {}
            for company in ["PT Erfi", "PT Heka"]:
                status_per_company[company] = _build_doc_sources_for_company(
                    rm, company, latest_batch_map, company_docs=company_docs
                ).to_status_dict()
            doc_status[rm["id"]] = status_per_company

        # ===== HITUNG JUMLAH PRODUK PEMAKAI TIAP BAHAN BAKU (Badge Counter) =====
        # Ambil SELURUH baris lewat pagination: query PostgREST tanpa .range
        # terpotong diam-diam oleh db.max-rows (default 1000) sehingga badge
        # bisa kurang dari jumlah sebenarnya. .order("id") = PK deterministik
        # (wajib untuk range-based pagination).
        try:
            usage_page_size = 1000

            def _fetch_usage_page(offset: int) -> list:
                page = (supabase.table("product_formula_lines")
                        .select("raw_material_id, product_id, products(is_deleted)")
                        .order("id")
                        .range(offset, offset + usage_page_size - 1)
                        .execute())
                return page.data or []

            usage_counts_map = usage_counts(paginate_all(_fetch_usage_page, usage_page_size))
            for rm in materials_data:
                rm["usage_count"] = usage_counts_map.get(rm["id"], 0)
        except Exception as e:
            # Fallback lama tetap: query gagal -> badge 0, error dicetak (jangan
            # disembunyikan diam-diam).
            print(f"Gagal hitung pemakaian bahan baku: {e}")
            for rm in materials_data:
                rm.setdefault("usage_count", 0)

        response = templates.TemplateResponse(
            request=request,
            name="raw_materials.html",
            context={
                "raw_materials": materials_data,
                "batches": batches_data,
                "ed_critical_batches": ed_critical_batches_for_tab,  # Filtered for ED tab
                "ed_notification_count": ed_critical_count,  # For immediate badge rendering
                "doc_status": doc_status,
                "current_user": current_user,
                "success_msg": success_msg,
                "error_msg": error_msg
            }
        )

        if success_msg:
            delete_flash_cookie(response, "success_msg")
        if error_msg:
            delete_flash_cookie(response, "error_msg")

        return response

    # ==================== API: PRODUK PEMAKAI BAHAN BAKU ====================
    @app.get("/raw-materials/{rm_id}/used-in-products")
    @offload_blocking
    def get_raw_material_used_in_products(rm_id: str, current_user: dict = Depends(get_current_user)):
        """API JSON: daftar produk yang memakai bahan baku tertentu di formula-nya."""
        try:
            rm_resp = supabase.table("raw_materials") \
                .select("id, nama_dagang, kode_bahan_baku") \
                .eq("id", rm_id).limit(1).execute()
            raw_material = (rm_resp.data or [None])[0]
            if not raw_material:
                return JSONResponse(
                    status_code=404,
                    content={"success": False, "error": "Bahan baku tidak ditemukan."}
                )

            lines_resp = supabase.table("product_formula_lines") \
                .select("percent_in_formula, products(id, nama_produk, perusahaan, is_deleted)") \
                .eq("raw_material_id", rm_id).execute()

            products_map = {}
            for ln in (lines_resp.data or []):
                product = ln.get("products")
                if isinstance(product, list):
                    product = product[0] if product else None
                if not product or not product.get("id"):
                    continue
                # Produk yang sudah soft-delete tidak ditampilkan sebagai pemakaian aktif.
                if product.get("is_deleted"):
                    continue
                pid = product["id"]
                if pid in products_map:
                    continue  # satu produk cukup tampil sekali
                try:
                    percent = float(ln.get("percent_in_formula") or 0)
                except (TypeError, ValueError):
                    percent = 0.0
                products_map[pid] = {
                    "product_id": pid,
                    "nama_produk": product.get("nama_produk") or "-",
                    "perusahaan": product.get("perusahaan") or "-",
                    "percent_in_formula": round(percent, 4),
                }

            products = sorted(products_map.values(), key=lambda p: p["nama_produk"].lower())
            return JSONResponse(status_code=200, content={
                "success": True,
                "raw_material": raw_material,
                "total_products": len(products),
                "products": products,
            })
        except Exception as e:
            # BE-08: detail teknis hanya ke log server, tidak ke klien.
            print(f"Gagal memuat daftar pemakaian bahan baku: {e}")
            return JSONResponse(status_code=500, content={"success": False, "error": "Gagal memuat data. Silakan coba lagi."})

    @app.post("/raw-materials/{rm_id}/quick-upload-company-doc")
    async def quick_upload_company_doc(
        request: Request,
        rm_id: str,
        perusahaan: str = Form(...),
        msds_file: UploadFile = File(None),
        spec_sheet_file: UploadFile = File(None),
        current_user: dict = Depends(get_current_user)
    ):
        # PENTING: ambil dulu spec_parameters yang sudah tersimpan sebelum manggil helper,
        # supaya field spesifikasi teks (Pemerian Standar, Batas pH, dst.) yang sudah diisi
        # sebelumnya TIDAK ke-timpa kosong oleh helper _upload_msds_and_upsert_company_doc
        # (helper itu selalu menimpa kolom spec_parameters dengan apa yang dikirim).
        import json

        try:
            rm_resp = supabase.table("raw_materials").select("kode_bahan_baku, nama_dagang, perusahaan").eq("id", rm_id).limit(1).execute()
        except Exception as e:
            print(f"Gagal memuat bahan baku {rm_id} untuk quick-upload: {e}")
            rm_resp = None
        rm_row = (rm_resp.data or [None])[0] if rm_resp else None
        if not rm_row:
            response = RedirectResponse(url="/raw-materials?tab=docs-tab", status_code=303)
            set_flash_cookie(response, "error_msg", "Bahan baku tidak ditemukan.")
            return response
        # SEC-02: guard sebelum helper menulis (upload storage + upsert company doc).
        if not assert_same_tenant(current_user, rm_row):
            log_activity(
                current_user, "edit", "raw_material_company_doc", rm_id,
                rm_row.get("nama_dagang") or rm_row.get("kode_bahan_baku") or rm_id,
                changes=[{"field": "perusahaan", "note": "ditolak: bukan milik perusahaan"}],
                request=request, outcome="rejected",
            )
            raise HTTPException(status_code=403, detail="Akses ditolak! Bahan baku bukan milik perusahaan Anda.")
        kode_bahan_baku = rm_row["kode_bahan_baku"]
        nama_bahan_baku = rm_row.get("nama_dagang") or kode_bahan_baku

        existing_resp = supabase.table("raw_material_company_docs") \
            .select("spec_parameters") \
            .eq("raw_material_id", rm_id).eq("perusahaan", perusahaan).execute()
        existing_specs = existing_resp.data[0]["spec_parameters"] if existing_resp.data else []
        spec_parameters_raw = json.dumps(existing_specs or [])

        try:
            uploaded_documents = await _upload_msds_and_upsert_company_doc(
                rm_id, kode_bahan_baku, perusahaan, spec_parameters_raw, msds_file, spec_sheet_file
            )
            response = RedirectResponse(url="/raw-materials?tab=docs-tab", status_code=303)
            if uploaded_documents:
                document_list = " dan ".join(uploaded_documents)
                log_activity(
                    current_user, "edit", "raw_material_company_doc", rm_id,
                    f"Upload cepat {document_list} untuk bahan baku {nama_bahan_baku} ({perusahaan})",
                    request=request
                )
                set_flash_cookie(response, "success_msg", "Dokumen berhasil diupload.")
            else:
                set_flash_cookie(response, "error_msg", "Tidak ada dokumen yang berhasil diupload.")
        except Exception as e:
            print(f"Gagal quick-upload company doc: {e}")
            response = RedirectResponse(url="/raw-materials?tab=docs-tab", status_code=303)
            set_flash_cookie(response, "error_msg", "Gagal upload dokumen. Coba lagi.")
        return response

    @app.get("/raw-materials/{rm_id}/spec-manual-preview")
    @offload_blocking
    def spec_manual_preview(
        rm_id: str,
        perusahaan: str = "",
        current_user: dict = Depends(get_current_user),
    ):
        """Preview PDF spesifikasi dari input teks manual (tanpa file upload).

        Bukan endpoint audit: hanya baca, tanpa ``log_activity``.
        """
        from app.bab2_pdf import inci_text, render_manual_spec_pdf

        rm_resp = supabase.table("raw_materials").select(
            "id, nama_dagang, kode_bahan_baku, produsen, perusahaan, "
            "raw_material_components(*), "
            "raw_material_composition_variants(*, raw_material_components(*))"
        ).eq("id", rm_id).limit(1).execute()
        rm_row = (rm_resp.data or [None])[0]
        if not rm_row:
            raise HTTPException(status_code=404, detail="Bahan baku tidak ditemukan.")

        if not assert_same_tenant(current_user, rm_row):
            raise HTTPException(
                status_code=403,
                detail="Akses ditolak! Bahan baku bukan milik perusahaan Anda.",
            )

        company = (perusahaan or rm_row.get("perusahaan") or "").strip()
        doc_resp = supabase.table("raw_material_company_docs").select(
            "spec_parameters"
        ).eq("raw_material_id", rm_id)
        if company:
            doc_resp = doc_resp.eq("perusahaan", company)
        doc_resp = doc_resp.limit(1).execute()
        doc_row = (doc_resp.data or [None])[0]
        # Baris lama bisa menyimpan spec_parameters sebagai string JSON; samakan
        # dengan perhitungan spec_text_ok di halaman daftar.
        params = _NormalizeSpecs.normalize((doc_row or {}).get("spec_parameters"))
        filled = [item for item in params if _NormalizeSpecs.has_value(item)]
        if not filled:
            raise HTTPException(status_code=404, detail="Spesifikasi manual belum diisi.")

        # Header "Nama INCI/Kimia": komponen varian default digabung "(and)".
        rm_row = {**rm_row, "inci_text": inci_text(_resolve_variant_components, rm_row, None)}
        pdf_bytes = render_manual_spec_pdf(templates, rm_row, filled, perusahaan=company)
        if pdf_bytes is None:
            raise HTTPException(status_code=500, detail="Gagal membuat preview PDF. Silakan coba lagi.")
        return Response(
            content=pdf_bytes,
            media_type="application/pdf",
            headers={"Content-Disposition": "inline"},
        )

    @app.get("/raw-materials/batches/{batch_id}/qc-manual-preview")
    @offload_blocking
    def qc_manual_preview(
        batch_id: str,
        current_user: dict = Depends(get_current_user),
    ):
        """Preview PDF catatan pemeriksaan dari input teks manual (tanpa file upload).

        Bukan endpoint audit: hanya baca, tanpa ``log_activity``.
        """
        from app.bab2_pdf import render_manual_qc_pdf

        batch_resp = supabase.table("raw_material_batches").select(
            "*, raw_materials(nama_dagang, perusahaan)"
        ).eq("id", batch_id).limit(1).execute()
        batch_row = (batch_resp.data or [None])[0]
        if not batch_row:
            raise HTTPException(status_code=404, detail="Batch tidak ditemukan.")

        rm_parent = batch_row.get("raw_materials")
        if isinstance(rm_parent, list):
            rm_parent = rm_parent[0] if rm_parent else None
        tenant_ok = assert_same_tenant(current_user, batch_row) and (
            not isinstance(rm_parent, dict) or assert_same_tenant(current_user, rm_parent)
        )
        if not tenant_ok:
            raise HTTPException(
                status_code=403,
                detail="Akses ditolak! Batch bukan milik perusahaan Anda.",
            )

        # qc_results legacy bisa berupa string JSON; template mengiterasinya sebagai list.
        batch_row = {**batch_row, "qc_results": _kc_results_from_batch(batch_row)}

        # Kolom Spesifikasi pada Catatan Pemeriksaan diambil dari spesifikasi manual
        # bahan baku untuk perusahaan batch ini (opsional; kosong -> "-").
        material = {"nama_dagang": (rm_parent or {}).get("nama_dagang") if isinstance(rm_parent, dict) else None}
        try:
            spec_resp = supabase.table("raw_material_company_docs").select(
                "spec_parameters"
            ).eq("raw_material_id", batch_row.get("raw_material_id")).eq(
                "perusahaan", batch_row.get("perusahaan")
            ).limit(1).execute()
            spec_row = (spec_resp.data or [None])[0]
            material["spec_parameters"] = _NormalizeSpecs.normalize((spec_row or {}).get("spec_parameters"))
        except Exception as exc:
            print(f"Gagal memuat spesifikasi untuk preview QC batch {batch_id}: {exc}")

        try:
            pdf_bytes = render_manual_qc_pdf(templates, batch_row, material=material)
        except Exception as exc:
            print(f"Gagal render preview QC batch {batch_id}: {exc}")
            pdf_bytes = None
        if pdf_bytes is None:
            raise HTTPException(status_code=500, detail="Gagal membuat preview PDF. Silakan coba lagi.")
        return Response(
            content=pdf_bytes,
            media_type="application/pdf",
            headers={"Content-Disposition": "inline"},
        )

    @app.post("/raw-materials/add")
    async def add_raw_material(
        request: Request,
        nama_dagang: str = Form(...),
        kode_bahan_baku: str = Form(...),
        tipe: str = Form(...),
        produsen: str = Form(None),
        journal_link: str = Form(None),
        msds_file_erfi: UploadFile = File(None),
        msds_file_heka: UploadFile = File(None),
        spec_sheet_file_erfi: UploadFile = File(None),
        spec_sheet_file_heka: UploadFile = File(None),
        inci_name: list[str] = Form(None),
        cas_number: list[str] = Form(None),
        function: list[str] = Form(None),
        percent_internal: list[float] = Form(None),
        is_bahan_aktif: list[str] = Form(None),
        spec_parameters_erfi: str = Form("[]"),
        spec_parameters_heka: str = Form("[]"),
        current_user: dict = Depends(get_current_user)
    ):
        nama_dagang = clean_visible_text(nama_dagang) or ""
        kode_bahan_baku = clean_visible_text(kode_bahan_baku) or ""
        produsen = clean_visible_text(produsen)

        # Validasi journal_link setelah atau sebelum tulis:
        # Validasi journal_link SEBELUM tulis apa pun: nilai tidak valid ->
        # redirect + cookie error, TIDAK ada insert (pola error_msg yang ada).
        try:
            journal_link_norm = normalize_journal_link(journal_link)
        except ValueError as exc:
            response = RedirectResponse(url="/raw-materials", status_code=303)
            set_flash_cookie(response, "error_msg", str(exc))
            return response

        # Payload raw_materials sekarang cuma identitas -- spec & MSDS udah pindah ke raw_material_company_docs
        insert_payload = {
            "nama_dagang": nama_dagang,
            "kode_bahan_baku": kode_bahan_baku,
            "tipe": tipe,
            "produsen": produsen,
            "journal_link": journal_link_norm,
        }

        kode_check = kode_bahan_baku.strip()
        existing_rm = supabase.table("raw_materials").select("id").eq("kode_bahan_baku", kode_check).execute()

        # JIKA GAGAL (Kode Dobel)
        if existing_rm.data:
            response = RedirectResponse(url="/raw-materials", status_code=303)
            set_flash_cookie(response, "error_msg", f"Kode '{kode_check}' udah terdaftar. Gunakan kode lain.")
            return response

        rm_resp = supabase.table("raw_materials").insert(insert_payload).execute()
        if not rm_resp.data:
            response = RedirectResponse(url="/raw-materials", status_code=303)
            set_flash_cookie(response, "error_msg", f"Gagal menyimpan bahan baku '{nama_dagang}'. Silakan coba lagi.")
            return response
        new_rm_id = rm_resp.data[0]["id"]

        log_activity(current_user, "create", "raw_material", new_rm_id, nama_dagang,
                   request=request)

        # --- Simpan spec + MSDS per perusahaan (kalau diisi) ---
        try:
            await _upload_msds_and_upsert_company_doc(new_rm_id, kode_check, "PT Erfi", spec_parameters_erfi, msds_file_erfi, spec_sheet_file_erfi)
            await _upload_msds_and_upsert_company_doc(new_rm_id, kode_check, "PT Heka", spec_parameters_heka, msds_file_heka, spec_sheet_file_heka)

            # Bahan baru selalu mulai dengan 1 varian default (nama dari produsen);
            # semua komponen breakdown nempel ke varian ini.
            default_variant_id = _ensure_default_variant(new_rm_id, produsen)

            if tipe == "single":
                given_inci = clean_visible_text(inci_name[0]) if (inci_name and inci_name[0]) else ""
                comp_data = {
                    "raw_material_id": new_rm_id,
                    "variant_id": default_variant_id,
                    "inci_name": given_inci if given_inci else nama_dagang, 
                    "cas_number": cas_number[0] if cas_number else None,
                    "function": function[0] if function else None,
                    "percent_internal": 100.0,
                    "is_bahan_aktif": _flag_bahan_aktif(is_bahan_aktif, 0),
                }
                supabase.table("raw_material_components").insert(comp_data).execute()

            elif tipe == "komposit" and inci_name:
                components = []
                for i in range(len(inci_name)):
                    cleaned_inci = clean_visible_text(inci_name[i])
                    if cleaned_inci:
                        components.append({
                            "raw_material_id": new_rm_id,
                            "variant_id": default_variant_id,
                            "inci_name": cleaned_inci,
                            "cas_number": cas_number[i] if i < len(cas_number) else None,
                            "function": function[i] if i < len(function) else None,
                            "percent_internal": percent_internal[i],
                            "is_bahan_aktif": _flag_bahan_aktif(is_bahan_aktif, i),
                        })
                if components:
                    supabase.table("raw_material_components").insert(components).execute()

            # JIKA BERHASIL: Set cookie tanda sukses lalu redirect
            response = RedirectResponse(url="/raw-materials", status_code=303)
            set_flash_cookie(response, "success_msg", f"Mantap! Bahan baku '{nama_dagang}' berhasil ditambahkan.")
            return response

        except Exception as e:
            print(f"\n🔴 [ERROR add_raw_material] Bahan baku '{nama_dagang}' (id={new_rm_id}) sudah tersimpan, tapi data pendukung (komponen INCI/dokumen) gagal: {e}")
            response = RedirectResponse(url="/raw-materials", status_code=303)
            set_flash_cookie(response, "error_msg", f"Bahan baku '{nama_dagang}' tersimpan, tapi ada data pendukung yang gagal disimpan. Silakan cek dan lengkapi lewat menu Edit.")
            return response

    @app.post("/raw-materials/quick-add")
    @offload_blocking
    def quick_add_raw_material(
        request: Request,
        nama_dagang: str = Form(...),
        kode_bahan_baku: str = Form(...),
        tipe: str = Form(...),
        produsen: str = Form(None),
        current_user: dict = Depends(get_current_user)
    ):
        nama_dagang = clean_visible_text(nama_dagang) or ""
        kode_bahan_baku = clean_visible_text(kode_bahan_baku) or ""
        produsen = clean_visible_text(produsen)
        kode_check = kode_bahan_baku.strip()
        # Cek duplikat kode (pola yang sama dengan add_raw_material)
        existing_rm = supabase.table("raw_materials").select("id").eq("kode_bahan_baku", kode_check).execute()

        if existing_rm.data:
            return JSONResponse(
                status_code=400,
                content={"success": False, "error": f"Kode '{kode_check}' udah terdaftar."}
            )

        insert_payload = {
            "nama_dagang": nama_dagang,
            "kode_bahan_baku": kode_check,
            "tipe": tipe,
            "produsen": produsen,
        }

        try:
            rm_resp = supabase.table("raw_materials").insert(insert_payload).execute()
            if not rm_resp.data:
                return JSONResponse(status_code=500, content={"success": False, "error": "Gagal menyimpan ke database."})

            new_rm = rm_resp.data[0]
            # Panggil log_activity (pola yang sama dengan add_raw_material)
            log_activity(current_user, "create", "raw_material", new_rm["id"], nama_dagang,
                       request=request)

            return JSONResponse(
                status_code=200,
                content={
                    "success": True,
                    "id": new_rm["id"],
                    "nama_dagang": new_rm["nama_dagang"],
                    "kode_bahan_baku": new_rm["kode_bahan_baku"]
                }
            )
        except Exception as e:
            # BE-08: detail teknis hanya ke log server, tidak ke klien.
            print(f"Gagal menambah bahan baku: {e}")
            return JSONResponse(status_code=500, content={"success": False, "error": "Gagal menyimpan bahan baku. Silakan coba lagi."})

    @app.post("/raw-materials/edit/{rm_id}")
    async def edit_raw_material(
        request: Request,
        rm_id: str,
        nama_dagang: str = Form(...),
        kode_bahan_baku: str = Form(...),
        tipe: str = Form(...),
        produsen: str = Form(None),
        journal_link: str = Form(None),
        inci_name: List[str] = Form(None),
        cas_number: List[str] = Form(None),
        function: List[str] = Form(None),
        percent_internal: List[float] = Form(None),
        is_bahan_aktif: List[str] = Form(None),
        msds_file_erfi: UploadFile = File(None),
        msds_file_heka: UploadFile = File(None),
        spec_sheet_file_erfi: UploadFile = File(None),
        spec_sheet_file_heka: UploadFile = File(None),
        spec_parameters_erfi: str = Form("[]"),
        spec_parameters_heka: str = Form("[]"),
        current_user: dict = Depends(get_current_user),
        variant_id: str = Form(None),
    ):
        nama_dagang = clean_visible_text(nama_dagang) or ""
        kode_bahan_baku = clean_visible_text(kode_bahan_baku) or ""
        produsen = clean_visible_text(produsen)

        # --- SEC-02: guard tenant PALING AWAL, sebelum query tulis apa pun ---
        # Urutan lama (cek duplikat kode -> cek varian + _ensure_default_variant
        # (TULIS) -> baru guard) membiarkan operasi tulis terjadi sebelum authz.
        # .limit(1) + cek kosong (bukan .single()) supaya baris yang hilang tidak
        # memicu PGRST116 -> 500 mentah; diperlakukan sebagai tidak ditemukan.
        try:
            old_rm_resp = supabase.table("raw_materials").select("*").eq("id", rm_id).limit(1).execute()
        except Exception as e:
            print(f"Gagal memuat bahan baku {rm_id} untuk edit: {e}")
            old_rm_resp = None
        old_rm = (old_rm_resp.data or [None])[0] if old_rm_resp else None
        if not old_rm:
            response = RedirectResponse(url="/raw-materials", status_code=303)
            set_flash_cookie(response, "error_msg", "Bahan baku tidak ditemukan.")
            return response

        # SEC-02 (future-proof): katalog bahan baku saat ini bersama (header
        # tanpa perusahaan -> helper fail-open). Bila baris punya perusahaan,
        # hanya perusahaan itu (atau admin) yang boleh mengubahnya.
        if not assert_same_tenant(current_user, old_rm):
            log_activity(
                current_user, "update", "raw_material", rm_id, nama_dagang,
                changes=[{"field": "perusahaan", "note": "ditolak: bukan milik perusahaan"}],
                request=request, outcome="rejected",
            )
            raise HTTPException(status_code=403, detail="Akses ditolak! Bahan baku bukan milik perusahaan Anda.")

        # Validasi journal_link setelah guard tenant (authz dulu), tapi SEBELUM
        # tulis apa pun: nilai tidak valid -> redirect + cookie error, TIDAK
        # ada update (pola error_msg yang ada di route ini).
        try:
            journal_link_norm = normalize_journal_link(journal_link)
        except ValueError as exc:
            response = RedirectResponse(url="/raw-materials", status_code=303)
            set_flash_cookie(response, "error_msg", str(exc))
            return response

        kode_check = " ".join(kode_bahan_baku.split())  # trim + collapse spasi ganda jadi 1
        existing_rm = supabase.table("raw_materials").select("id").eq("kode_bahan_baku", kode_check).neq("id", rm_id).execute()

        if existing_rm.data:
            raise HTTPException(status_code=400, detail=f"Gagal Edit! Kode '{kode_check}' sudah dipakai oleh bahan baku lain.")

        # --- Target varian yang lagi diedit (form baru kirim variant_id; form lama
        #     / tanpa kirim = varian default, get-or-create biar selalu ada) ---
        editing_variant_id = (variant_id or "").strip() or None
        if editing_variant_id:
            variant_check = supabase.table("raw_material_composition_variants") \
                .select("id").eq("id", editing_variant_id).eq("raw_material_id", rm_id) \
                .limit(1).execute()
            if not variant_check.data:
                raise HTTPException(status_code=400, detail="Varian yang dipilih tidak cocok dengan bahan baku ini.")
        else:
            editing_variant_id = _ensure_default_variant(rm_id, produsen)

        old_company_docs_resp = supabase.table("raw_material_company_docs").select("*").eq("raw_material_id", rm_id).execute()
        old_company_docs = {d["perusahaan"]: d for d in (old_company_docs_resp.data or [])}
        # --- Ambil data komponen LAMA buat dibandingin (scoped ke varian yang lagi
        #     diedit + sisa legacy tanpa varian) ---
        old_components_resp = supabase.table("raw_material_components").select("*").eq("raw_material_id", rm_id).order("id").execute()
        old_components = [
            c for c in (old_components_resp.data or [])
            if c.get("variant_id") in (None, editing_variant_id)
        ]

        # --- Bangun dan VALIDASI list komponen BARU dari form (sebelum tulis apa pun) ---
        new_components = []
        validation_error = None
        if tipe == "single":
            given_inci = clean_visible_text(inci_name[0]) if (inci_name and inci_name[0]) else ""
            comp_data = {
                "inci_name": given_inci if given_inci else nama_dagang,
                "cas_number": cas_number[0] if cas_number else None,
                "function": function[0] if function else None,
                "percent_internal": 100.0,
                "is_bahan_aktif": _flag_bahan_aktif(is_bahan_aktif, 0),
            }
            new_components.append(comp_data)
        elif tipe == "komposit" and inci_name:
            n = len(inci_name)
            for field_name, field_list in (("cas_number", cas_number), ("function", function),
                                           ("percent_internal", percent_internal)):
                if field_list is not None and len(field_list) < n:
                    validation_error = (
                        f"Data komponen tidak lengkap: daftar {field_name} memiliki "
                        f"{len(field_list)} entri untuk {n} bahan. Periksa formulir dan coba lagi."
                    )
                    break
            if validation_error is None:
                for i in range(n):
                    cleaned_inci = clean_visible_text(inci_name[i])
                    if cleaned_inci:
                        try:
                            _pct = Decimal(str(percent_internal[i]))
                        except (InvalidOperation, ValueError, TypeError):
                            _pct = None
                        if _pct is None or not _pct.is_finite():
                            validation_error = (
                                f"Persentase baris {i + 1} tidak valid. "
                                "Gunakan angka desimal sederhana."
                            )
                            break
                        if _pct < 0 or _pct > 100:
                            validation_error = (
                                f"Persentase baris {i + 1} harus antara 0 dan 100."
                            )
                            break
                        new_components.append({
                            "inci_name": cleaned_inci,
                            "cas_number": cas_number[i] if i < len(cas_number) else None,
                            "function": function[i] if i < len(function) else None,
                            "percent_internal": float(_pct),
                            "is_bahan_aktif": _flag_bahan_aktif(is_bahan_aktif, i),
                        })
        if validation_error is not None:
            response = RedirectResponse(url="/raw-materials", status_code=303)
            set_flash_cookie(response, "error_msg", validation_error)
            return response

        # --- Bandingin komponen lama vs baru (scoped ke varian yang lagi diedit) ---
        changes = []
        old_map = {c["inci_name"]: c for c in old_components}
        new_map = {c["inci_name"]: c for c in new_components}
        variant_label = ""
        variant_name_resp = supabase.table("raw_material_composition_variants") \
            .select("nama_varian").eq("id", editing_variant_id).limit(1).execute()
        if variant_name_resp.data:
            variant_label = f" [varian {variant_name_resp.data[0].get('nama_varian')}]"

        for inci in set(old_map.keys()) - set(new_map.keys()):
            changes.append({"field": f"Bahan ({inci}){variant_label}", "note": "Dihapus dari breakdown"})
        for inci in set(new_map.keys()) - set(old_map.keys()):
            changes.append({"field": f"Bahan ({inci}){variant_label}", "note": "Ditambahkan ke breakdown"})
        for inci in set(old_map.keys()) & set(new_map.keys()):
            old_c = old_map[inci]
            new_c = new_map[inci]
            if old_c.get("is_bahan_aktif") != new_c.get("is_bahan_aktif"):
                 changes.append({"field": f"Bahan Aktif ({inci}){variant_label}", "old": "Ya" if old_c.get("is_bahan_aktif") else "Tidak", "new": "Ya" if new_c.get("is_bahan_aktif") else "Tidak"})
            if float(old_c.get("percent_internal", 0)) != float(new_c.get("percent_internal", 0)):
                 changes.append({"field": f"Persentase ({inci}){variant_label}", "old": f"{old_c.get('percent_internal')}%", "new": f"{new_c.get('percent_internal')}%"})
            if (old_c.get("function") or "") != (new_c.get("function") or ""):
                 changes.append({"field": f"Fungsi ({inci}){variant_label}", "old": old_c.get("function") or "-", "new": new_c.get("function") or "-"})
            if (old_c.get("cas_number") or "") != (new_c.get("cas_number") or ""):
                 changes.append({"field": f"CAS Number ({inci}){variant_label}", "old": old_c.get("cas_number") or "-", "new": new_c.get("cas_number") or "-"})

        # 1. UPDATE IDENTITAS DI RAW_MATERIALS (spec & MSDS udah pindah ke raw_material_company_docs)
        # journal_link = None (form kosong) secara eksplisit mengosongkan kolom
        # (NULL); _build_diff_changes menormalisasi "" vs None jadi satu, jadi
        # tidak muncul diff palsu.
        update_data = {
            "nama_dagang": nama_dagang,
            "kode_bahan_baku": kode_check,
            "tipe": tipe,
            "produsen": produsen,
            "journal_link": journal_link_norm,
        }
        supabase.table("raw_materials").update(update_data).eq("id", rm_id).execute()

        # --- Bandingin perubahan identitas buat activity log ---
        field_labels = {
            "nama_dagang": "Nama Dagang",
            "kode_bahan_baku": "Kode Bahan Baku",
            "tipe": "Tipe",
            "produsen": "Produsen",
            "journal_link": "Link Jurnal",
        }
        changes.extend(_build_diff_changes(old_rm, update_data, field_labels))

        # --- Bandingin perubahan spesifikasi & dokumen per perusahaan ---
        import json as _json_diff
        for company, spec_raw, msds_file, spec_sheet_file in [
            ("PT Erfi", spec_parameters_erfi, msds_file_erfi, spec_sheet_file_erfi),
            ("PT Heka", spec_parameters_heka, msds_file_heka, spec_sheet_file_heka),
        ]:
            old_doc = old_company_docs.get(company, {})
            try:
                new_specs = _json_diff.loads(spec_raw) if spec_raw else []
            except Exception:
                new_specs = []
            old_specs = old_doc.get("spec_parameters") or []
            old_map = {i.get("key"): (i.get("value") or "").strip() for i in old_specs if isinstance(i, dict)}
            new_map = {i.get("key"): (i.get("value") or "").strip() for i in new_specs if isinstance(i, dict)}
            for key in set(list(old_map.keys()) + list(new_map.keys())):
                if old_map.get(key, "") != new_map.get(key, ""):
                    changes.append({"field": f"Spek {key} ({company})", "old": old_map.get(key) or "-", "new": new_map.get(key) or "-"})
            if msds_file and msds_file.filename:
                changes.append({"field": f"MSDS ({company})", "note": "File diganti"})
            if spec_sheet_file and spec_sheet_file.filename:
                changes.append({"field": f"PDF Spesifikasi ({company})", "note": "File diganti"})

        # 2. UPSERT SPEC + MSDS PER PERUSAHAAN
        await _upload_msds_and_upsert_company_doc(rm_id, kode_check, "PT Erfi", spec_parameters_erfi, msds_file_erfi, spec_sheet_file_erfi)
        await _upload_msds_and_upsert_company_doc(rm_id, kode_check, "PT Heka", spec_parameters_heka, msds_file_heka, spec_sheet_file_heka)

        # --- Sisa kode management komponen INCI lu di bawah biarkan utuh ---
        # ATOMIK via RPC replace_raw_material_components (C-07, migrasi 013):
        # fungsi menghapus baris variant_id NULL + varian yang diedit dan
        # menyisipkan baru dalam SATU transaksi. Tanpa migrasi 013: rpc
        # melempar dan komponen TIDAK berubah.
        # p_components dikirim sebagai list Python (array JSON), bukan string
        # JSON — pola yang sama dengan replace_product_formula (migrasi 010);
        # string sampai sebagai string scalar dan ditolak jsonb_typeof='array'.
        _payload = [{
            "raw_material_id": rm_id,
            "variant_id": editing_variant_id,
            "inci_name": c["inci_name"],
            "cas_number": c.get("cas_number"),
            "function": c.get("function"),
            "percent_internal": c["percent_internal"],
            "is_bahan_aktif": c.get("is_bahan_aktif"),
        } for c in new_components]
        _rpc_written = 0
        try:
            _rpc_result = supabase.rpc(
                "replace_raw_material_components",
                {
                    "p_raw_material_id": rm_id,
                    "p_variant_id": editing_variant_id,
                    "p_components": _payload,
                },
            ).execute()
            _rpc_written = int((_rpc_result.data if _rpc_result.data is not None else 0) or 0)
        except Exception as e:
            print(f"🚫 [RM COMPONENTS RPC FAILED] rm={rm_id} reason={type(e).__name__}")
            log_activity(current_user, "update", "raw_material", rm_id, nama_dagang, changes,
                       request=request, outcome="failed")
            response = RedirectResponse(url="/raw-materials", status_code=303)
            set_flash_cookie(response, "error_msg", "Komponen tidak berubah: penyimpanan atomik belum terpasang atau gagal. Periksa kembali komponen dan coba lagi.")
            return response

        if changes:
            log_activity(current_user, "update", "raw_material", rm_id, nama_dagang, changes,
                       request=request, outcome="success")

        return RedirectResponse(url="/raw-materials", status_code=303)

    @app.post("/raw-materials/delete/{rm_id}")
    @offload_blocking
    def delete_raw_material(request: Request, rm_id: str,
                                  current_user: dict = Depends(get_current_user)):
        # Cek dulu apakah bahan baku ini masih dipakai di formula produk manapun
        usage_check = supabase.table("product_formula_lines").select("product_id, products(nama_produk)").eq("raw_material_id", rm_id).execute()

        if usage_check.data:
            jumlah_pemakaian = len(usage_check.data)
            # Ambil daftar nama produk
            produk_terkait = []
            for line in usage_check.data:
                if line.get("products") and line.get("products").get("nama_produk"):
                    produk_terkait.append(f"{line.get('products').get('nama_produk')} (ID: {line.get('product_id')})")

            produk_str = ", ".join(produk_terkait[:3]) # Limit ke 3 produk pertama
            if len(produk_terkait) > 3:
                produk_str += "..."

            return RedirectResponse(
                url=f"/raw-materials?error=Bahan+baku+ini+masih+dipakai+di+{jumlah_pemakaian}+formula+produk:+{produk_str.replace(' ', '+')}",
                status_code=303
            )

        # Ambil nama-nya dulu sebelum dihapus, biar activity log masih kebaca gak "id doang"
        # .limit(1) + cek kosong (bukan .single()) supaya baris yang sudah hilang
        # tidak memicu PGRST116 -> 500 mentah.
        try:
            rm_before = supabase.table("raw_materials").select("nama_dagang, perusahaan").eq("id", rm_id).limit(1).execute()
        except Exception as e:
            print(f"Gagal memuat bahan baku {rm_id} sebelum hapus: {e}")
            rm_before = None
        rm_row = (rm_before.data or [None])[0] if rm_before else None
        if not rm_row:
            response = RedirectResponse(url="/raw-materials", status_code=303)
            set_flash_cookie(response, "error_msg", "Bahan baku tidak ditemukan (mungkin sudah dihapus).")
            return response
        nama_sebelum_hapus = rm_row.get("nama_dagang") or rm_id

        # SEC-02 (future-proof): sama seperti edit -- baris katalog saat ini
        # fail-open (tanpa perusahaan); guard aktif bila baris punya perusahaan.
        if not assert_same_tenant(current_user, rm_row):
            log_activity(
                current_user, "delete", "raw_material", rm_id, nama_sebelum_hapus,
                changes=[{"field": "perusahaan", "note": "ditolak: bukan milik perusahaan"}],
                request=request, outcome="rejected",
            )
            raise HTTPException(status_code=403, detail="Akses ditolak! Bahan baku bukan milik perusahaan Anda.")

        try:
            # Cascade delete: kumpulkan semua URL file (batch: CoA/Halal/CPBB, company docs: Spek/MSDS)
            # sebelum baris DB-nya dihapus, biar filenya juga ikut dibersihkan dari storage
            batches_resp = supabase.table("raw_material_batches") \
                .select("coa_file_url, halal_batch_file_url, qc_report_file_url") \
                .eq("raw_material_id", rm_id).execute()
            docs_resp = supabase.table("raw_material_company_docs") \
                .select("msds_file_url, spec_sheet_file_url") \
                .eq("raw_material_id", rm_id).execute()

            urls_to_delete = []
            for b in (batches_resp.data or []):
                urls_to_delete += [b.get("coa_file_url"), b.get("halal_batch_file_url"), b.get("qc_report_file_url")]
            for d in (docs_resp.data or []):
                urls_to_delete += [d.get("msds_file_url"), d.get("spec_sheet_file_url")]

            for url in urls_to_delete:
                if not url:
                    continue
                bucket, path = _parse_storage_url(url)
                if bucket and path:
                    remove_result = object_store.remove_from_all_backends(
                        bucket, path, client=supabase
                    )
                    failed = object_store.failed_backends(remove_result)
                    if failed:
                        print(
                            f"Gagal hapus file storage {path}; "
                            f"backend: {', '.join(failed)}"
                        )

            # Hapus baris-baris dependent dulu, baru bahan bakunya sendiri
            supabase.table("raw_material_batches").delete().eq("raw_material_id", rm_id).execute()
            supabase.table("raw_material_company_docs").delete().eq("raw_material_id", rm_id).execute()
            supabase.table("raw_material_components").delete().eq("raw_material_id", rm_id).execute()
            # Varian komposisi ikut dibersihkan (FK raw_material_id pakai CASCADE,
            # tapi di sini eksplisit biar tetap bersih walau skema belum migrasi penuh)
            supabase.table("raw_material_composition_variants").delete().eq("raw_material_id", rm_id).execute()
            supabase.table("raw_materials").delete().eq("id", rm_id).execute()
        except Exception as e:
            print(f"Gagal hapus raw_material {rm_id}: {e}")
            return RedirectResponse(url="/raw-materials?error=Gagal+menghapus+bahan+baku.+Coba+lagi+atau+hubungi+admin.", status_code=303)

        log_activity(current_user, "delete", "raw_material", rm_id, nama_sebelum_hapus,
                   request=request)

        return RedirectResponse(url="/raw-materials?success=Bahan+baku+beserta+seluruh+riwayat+batch+%26+dokumen+terkait+berhasil+dihapus", status_code=303)

    # ==================== ENDPOINT KELOLA VARIAN KOMPOSISI ====================
    def _variant_rpc(fn_name: str, rm_id: str, variant_id: str) -> dict:
        """Panggil fungsi atomik varian (migrasi 017) dan kembalikan dict hasilnya.

        Hasil jsonb dari PostgREST berupa dict (atau list berisi satu dict pada
        sebagian versi klien). Hasil kosong/tak terbaca dianggap gagal supaya
        tidak pernah dianggap sukses diam-diam.
        """
        resp = supabase.rpc(fn_name, {
            "p_raw_material_id": rm_id,
            "p_variant_id": variant_id,
        }).execute()
        data = getattr(resp, "data", None)
        if isinstance(data, list):
            data = data[0] if len(data) == 1 else None
        if not isinstance(data, dict) or "result" not in data:
            raise RuntimeError(f"hasil fungsi {fn_name} tidak terbaca: {data!r}")
        return data

    @app.get("/raw-materials/{rm_id}/variants")
    @offload_blocking
    def list_raw_material_variants(
        rm_id: str,
        include: str | None = None,
        current_user: dict = Depends(get_current_user),
    ):
        """JSON daftar varian sebuah bahan baku (dipakai modal edit + Fase 4 formula).

        Tanpa ``include=components`` respons tetap sama seperti sebelumnya.
        Dengan ``include=components`` setiap varian membawa komponen INCI
        terurut, plus ``legacy_components`` (hanya diisi kalau bahan baku belum
        punya varian).
        """
        if (include or "").strip().lower() != "components":
            resp = supabase.table("raw_material_composition_variants") \
                .select("id, nama_varian, is_default") \
                .eq("raw_material_id", rm_id).order("created_at").execute()
            return JSONResponse(content={"success": True, "variants": resp.data or []})

        resp = supabase.table("raw_material_composition_variants") \
            .select(
                "id, nama_varian, is_default, "
                "raw_material_components(inci_name, function, percent_internal, is_bahan_aktif)"
            ) \
            .eq("raw_material_id", rm_id).order("created_at").execute()
        variants = normalize_variants(resp.data or [])

        legacy_components = []
        if not variants:
            legacy_resp = supabase.table("raw_material_components") \
                .select("inci_name, function, percent_internal, is_bahan_aktif") \
                .eq("raw_material_id", rm_id) \
                .is_("variant_id", None) \
                .execute()
            legacy_components = normalize_components(legacy_resp.data or [])

        return JSONResponse(content={
            "success": True,
            "variants": variants,
            "legacy_components": legacy_components,
        })

    @app.post("/raw-materials/{rm_id}/variants/add")
    @offload_blocking
    def add_raw_material_variant(
        request: Request,
        rm_id: str,
        nama_varian: str = Form(...),
        current_user: dict = Depends(get_current_user),
    ):
        nama = clean_visible_text(nama_varian) or ""
        if not nama:
            response = RedirectResponse(url="/raw-materials", status_code=303)
            set_flash_cookie(response, "error_msg", "Nama varian/produsen wajib diisi.")
            return response
        rm_check = supabase.table("raw_materials").select("id, nama_dagang, perusahaan").eq("id", rm_id).limit(1).execute()
        if not rm_check.data:
            raise HTTPException(status_code=404, detail="Bahan baku tidak ditemukan.")
        # SEC-02: guard sebelum insert varian (sebelumnya tulis tanpa authz).
        if not assert_same_tenant(current_user, rm_check.data[0]):
            log_activity(
                current_user, "create", "raw_material_variant", rm_id,
                f"{rm_check.data[0].get('nama_dagang')} / {nama}",
                changes=[{"field": "perusahaan", "note": "ditolak: bukan milik perusahaan"}],
                request=request, outcome="rejected",
            )
            raise HTTPException(status_code=403, detail="Akses ditolak! Bahan baku bukan milik perusahaan Anda.")
        dup = supabase.table("raw_material_composition_variants") \
            .select("id").eq("raw_material_id", rm_id).ilike("nama_varian", nama).limit(1).execute()
        if dup.data:
            response = RedirectResponse(url="/raw-materials", status_code=303)
            set_flash_cookie(response, "error_msg", f"Varian '{nama}' sudah ada untuk bahan ini.")
            return response
        new_variant = supabase.table("raw_material_composition_variants").insert({
            "raw_material_id": rm_id,
            "nama_varian": nama,
            "is_default": False,
        }).execute()
        log_activity(current_user, "create", "raw_material_variant", new_variant.data[0]["id"], f"{rm_check.data[0].get('nama_dagang')} / {nama}",
                       request=request)
        response = RedirectResponse(url="/raw-materials", status_code=303)
        set_flash_cookie(response, "success_msg", f"Varian '{nama}' berhasil ditambahkan. Isi breakdown INCI-nya lewat menu Edit.")
        return response

    @app.post("/raw-materials/{rm_id}/variants/{variant_id}/set-default")
    @offload_blocking
    def set_default_raw_material_variant(request: Request, rm_id: str, variant_id: str,
                                              current_user: dict = Depends(get_current_user)):
        target = supabase.table("raw_material_composition_variants") \
            .select("id, nama_varian, raw_material_id").eq("id", variant_id).limit(1).execute()
        if not target.data or target.data[0].get("raw_material_id") != rm_id:
            raise HTTPException(status_code=400, detail="Varian yang dipilih tidak cocok dengan bahan baku ini.")
        # SEC-02: guard sebelum update is_default (sebelumnya tulis tanpa authz).
        rm_check = supabase.table("raw_materials").select("id, nama_dagang, perusahaan").eq("id", rm_id).limit(1).execute()
        if not rm_check.data:
            raise HTTPException(status_code=404, detail="Bahan baku tidak ditemukan.")
        if not assert_same_tenant(current_user, rm_check.data[0]):
            log_activity(
                current_user, "update", "raw_material_variant", variant_id,
                f"{rm_check.data[0].get('nama_dagang')} / {target.data[0].get('nama_varian')}",
                changes=[{"field": "perusahaan", "note": "ditolak: bukan milik perusahaan"}],
                request=request, outcome="rejected",
            )
            raise HTTPException(status_code=403, detail="Akses ditolak! Bahan baku bukan milik perusahaan Anda.")
        # ATOMIK via RPC set_default_raw_material_variant (migrasi 017): baris
        # bahan baku induk dikunci FOR UPDATE, jadi dua set-default/hapus
        # bersamaan untuk bahan baku yang sama berantre dan invarian "tepat 1
        # default" terjaga. TIDAK ada fallback UPDATE manual: bila fungsi belum
        # ada/gagal, transaksi rollback dan data tidak berubah.
        try:
            rpc_result = _variant_rpc("set_default_raw_material_variant", rm_id, variant_id)
        except Exception as e:
            print(f"Gagal set default varian {variant_id} bahan baku {rm_id} (RPC set_default_raw_material_variant): {e}")
            log_activity(
                current_user, "update", "raw_material_variant", variant_id,
                f"{target.data[0].get('nama_varian')} (jadi default)",
                changes=[{"field": "Default", "note": "gagal; default tidak berubah (RPC atomik gagal)"}],
                request=request, outcome="failed",
            )
            response = RedirectResponse(url="/raw-materials", status_code=303)
            set_flash_cookie(response, "error_msg", "Gagal mengubah varian default. Tidak ada perubahan; silakan coba lagi.")
            return response
        if rpc_result.get("result") != "updated":
            raise HTTPException(status_code=400, detail="Varian yang dipilih tidak cocok dengan bahan baku ini.")
        log_activity(current_user, "update", "raw_material_variant", variant_id, f"{target.data[0].get('nama_varian')} (jadi default)",
                       request=request)
        response = RedirectResponse(url="/raw-materials", status_code=303)
        set_flash_cookie(response, "success_msg", f"Varian '{target.data[0].get('nama_varian')}' sekarang jadi varian default.")
        return response

    @app.post("/raw-materials/{rm_id}/variants/{variant_id}/delete")
    @offload_blocking
    def delete_raw_material_variant(request: Request, rm_id: str, variant_id: str,
                                         current_user: dict = Depends(get_current_user)):
        target = supabase.table("raw_material_composition_variants") \
            .select("id, nama_varian, is_default, raw_material_id").eq("id", variant_id).limit(1).execute()
        if not target.data or target.data[0].get("raw_material_id") != rm_id:
            raise HTTPException(status_code=400, detail="Varian yang dipilih tidak cocok dengan bahan baku ini.")
        nama_varian = target.data[0].get("nama_varian") or variant_id

        # SEC-02: guard sebelum delete komponen/varian (sebelumnya tulis tanpa authz).
        rm_check = supabase.table("raw_materials").select("id, nama_dagang, perusahaan").eq("id", rm_id).limit(1).execute()
        if not rm_check.data:
            raise HTTPException(status_code=404, detail="Bahan baku tidak ditemukan.")
        if not assert_same_tenant(current_user, rm_check.data[0]):
            log_activity(
                current_user, "delete", "raw_material_variant", variant_id, nama_varian,
                changes=[{"field": "perusahaan", "note": "ditolak: bukan milik perusahaan"}],
                request=request, outcome="rejected",
            )
            raise HTTPException(status_code=403, detail="Akses ditolak! Bahan baku bukan milik perusahaan Anda.")

        # ATOMIK via RPC delete_raw_material_variant (migrasi 017). Baris bahan
        # baku induk dikunci FOR UPDATE, lalu DI DALAM transaksi yang sama:
        #   Guard 1: minimal 1 varian tersisa (dihitung setelah lock, sehingga
        #            dua penghapusan bersamaan tidak bisa mengosongkan bahan baku),
        #   Guard 2: tolak varian yang masih dipakai di formula produk,
        #   hapus komponen + varian, lalu jaga tepat 1 default.
        # TIDAK ada fallback DELETE manual: bila fungsi belum ada/gagal,
        # transaksi rollback dan data tidak berubah.
        try:
            rpc_result = _variant_rpc("delete_raw_material_variant", rm_id, variant_id)
        except Exception as e:
            print(f"Gagal hapus varian {variant_id} bahan baku {rm_id} (RPC delete_raw_material_variant): {e}")
            log_activity(
                current_user, "delete", "raw_material_variant", variant_id, nama_varian,
                changes=[{"field": "Varian", "note": "gagal; varian tidak diubah (RPC atomik gagal)"}],
                request=request, outcome="failed",
            )
            response = RedirectResponse(url="/raw-materials", status_code=303)
            set_flash_cookie(response, "error_msg", f"Gagal menghapus varian '{nama_varian}'. Tidak ada perubahan; silakan coba lagi.")
            return response

        result_code = rpc_result.get("result")
        if result_code == "not_found":
            raise HTTPException(status_code=400, detail="Varian yang dipilih tidak cocok dengan bahan baku ini.")
        if result_code == "last_variant":
            response = RedirectResponse(url="/raw-materials", status_code=303)
            set_flash_cookie(response, "error_msg", f"Varian '{nama_varian}' tidak bisa dihapus karena ini satu-satunya varian yang tersisa.")
            return response
        if result_code == "in_use":
            produk_list = [str(n) for n in (rpc_result.get("products") or []) if n]
            produk_str = ", ".join(produk_list[:3])
            if len(produk_list) > 3:
                produk_str += "..."
            response = RedirectResponse(url="/raw-materials", status_code=303)
            set_flash_cookie(response, "error_msg", f"Varian '{nama_varian}' masih dipakai di formula produk: {produk_str}. Pindahkan dulu ke varian lain sebelum menghapus.")
            return response
        if result_code != "deleted":
            print(f"Hasil RPC delete_raw_material_variant tak dikenal untuk varian {variant_id}: {rpc_result!r}")
            log_activity(
                current_user, "delete", "raw_material_variant", variant_id, nama_varian,
                changes=[{"field": "Varian", "note": "gagal; hasil fungsi atomik tidak dikenali"}],
                request=request, outcome="failed",
            )
            response = RedirectResponse(url="/raw-materials", status_code=303)
            set_flash_cookie(response, "error_msg", f"Gagal menghapus varian '{nama_varian}'. Silakan coba lagi.")
            return response

        log_activity(current_user, "delete", "raw_material_variant", variant_id, nama_varian,
                   request=request)
        response = RedirectResponse(url="/raw-materials", status_code=303)
        set_flash_cookie(response, "success_msg", f"Varian '{nama_varian}' berhasil dihapus.")
        return response

    @app.post("/raw-materials/batches/add")
    async def add_material_batch(
        request: Request,
        raw_material_id: str = Form(...),
        no_batch: str = Form(...),
        supplier: str = Form(...),
        tanggal_terima_sampel: str = Form(...),
        tanggal_ed: str = Form(...),
        kesimpulan: str = Form(...),
        perusahaan: str = Form(...),
        asal_negara: str = Form(None),
        nama_produsen: str = Form(None),
        tanggal_sampling: str = Form(None),
        qc_signer: str = Form(None),
        qa_signer: str = Form(None),
        mengetahui_signer: str = Form(None),
        qc_results: str = Form("[]"),
        harga_per_kg: float = Form(0.0),
        coa_file: UploadFile = File(None),
        halal_file: UploadFile = File(None),
        qc_report_file: UploadFile = File(None),
        quantity: float = Form(None),
        quantity_unit: str = Form(None),
        keterangan: str = Form(None),
        current_user: dict = Depends(get_current_user)
    ):
        import json

        no_batch = clean_visible_text(no_batch) or ""
        supplier = clean_visible_text(supplier) or ""
        nama_produsen = clean_visible_text(nama_produsen)
        qc_signer = clean_visible_text(qc_signer)
        qa_signer = clean_visible_text(qa_signer)
        mengetahui_signer = clean_visible_text(mengetahui_signer)

        # SEC-02: guard tenant PALING AWAL, sebelum upload storage dan insert
        # apa pun. Tenant batch = perusahaan bahan baku induk (raw_material_id)
        # DAN nilai form `perusahaan` (new_company); keduanya harus lolos
        # helper. Bahan baku induk yang TIDAK DITEMUKAN -> helper memperlakukannya
        # tanpa perusahaan (perilaku lama; insert tetap dikawal FK). Pembacaan
        # yang GAGAL (exception) menolak tulis -- fail-closed -- supaya gangguan
        # DB sesaat tidak melewati otorisasi.
        try:
            rm_batch_parent = supabase.table("raw_materials").select(
                "id, nama_dagang, perusahaan").eq("id", raw_material_id).limit(1).execute()
            rm_parent_row = (rm_batch_parent.data or [None])[0]
        except Exception as e:
            print(f"Gagal memuat bahan baku induk {raw_material_id} untuk guard batch: {e}")
            response = RedirectResponse(url="/raw-materials", status_code=303)
            set_flash_cookie(response, "error_msg", "Gagal memverifikasi akses bahan baku. Silakan coba lagi.")
            return response
        if not assert_same_tenant(current_user, rm_parent_row, new_company=perusahaan):
            log_activity(
                current_user, "create", "raw_material_batch", None,
                f"Batch {no_batch.strip()}",
                changes=[{"field": "perusahaan", "note": "ditolak: bahan baku induk/perusahaan form bukan milik perusahaan"}],
                request=request, outcome="rejected",
            )
            raise HTTPException(status_code=403, detail="Akses ditolak! Bahan baku/perusahaan bukan milik perusahaan Anda.")

        clean_batch = "".join(c for c in no_batch if c.isalnum() or c in ('-', '_')).strip()
        # Sufiks unik per operasi. Path file WAJIB unik supaya:
        #   - upload baru tidak menimpa file lama milik batch lain yang nomor
        #     batch-nya sama (dulu path-nya cuma "coa/coa_{batch}.pdf"),
        #   - objek yang dibuat operasi ini dijamin belum ada sebelumnya, jadi
        #     aman dihapus kalau penyimpanan ke database gagal.
        upload_uid = uuid4().hex[:8]

        # 1. Parse string data QC Aktual dari frontend ke Python list
        try:
            parsed_qc = json.loads(qc_results)
        except Exception as e:
            print(f"Gagal parsing qc_results: {e}")
            parsed_qc = []

        coa_url = None
        halal_url = None
        qc_report_url = None
        uploaded_paths: list = []   # objek yang dibuat operasi ini saja
        upload_errors: list = []    # nama dokumen yang gagal diunggah

        # 2. Proses Upload CoA jika ada filenya
        if coa_file and coa_file.filename:
            try:
                coa_bytes = await coa_file.read()
                _err = validate_pdf_bytes(coa_bytes, "File CoA")
                if _err:
                    raise ValueError(_err)
                coa_path = f"coa/coa_{clean_batch}_{upload_uid}.pdf"

                object_store.upload_pdf("raw-material-docs", coa_path, coa_bytes, client=supabase)
                uploaded_paths.append(coa_path)
                coa_url = object_store.public_url("raw-material-docs", coa_path, client=supabase)
                print("--> Sukses upload CoA.")
            except Exception as e:
                print(f"Gagal upload CoA: {e}")
                upload_errors.append("CoA")

        # 3. Proses Upload Halal Cert jika ada filenya
        if halal_file and halal_file.filename:
            try:
                halal_bytes = await halal_file.read()
                _err = validate_pdf_bytes(halal_bytes, "File Halal")
                if _err:
                    raise ValueError(_err)
                halal_path = f"halal/halal_{clean_batch}_{upload_uid}.pdf"

                object_store.upload_pdf("raw-material-docs", halal_path, halal_bytes, client=supabase)
                uploaded_paths.append(halal_path)
                halal_url = object_store.public_url("raw-material-docs", halal_path, client=supabase)
                print("--> Sukses upload Halal.")
            except Exception as e:
                print(f"Gagal upload Halal Cert: {e}")
                upload_errors.append("Halal")

        # 3b. Proses Upload Laporan Pemeriksaan Aktual (opsional) -- kalau QC punya dokumen
        # fisik/scan hasil pemeriksaan, ini dipake nanti jadi prioritas dibanding versi generate dari qc_results
        if qc_report_file and qc_report_file.filename:
            try:
                qc_report_bytes = await qc_report_file.read()
                _err = validate_pdf_bytes(qc_report_bytes, "File Laporan Pemeriksaan")
                if _err:
                    raise ValueError(_err)
                qc_report_path = f"qc-reports/qcreport_{clean_batch}_{upload_uid}.pdf"

                object_store.upload_pdf("raw-material-docs", qc_report_path, qc_report_bytes, client=supabase)
                uploaded_paths.append(qc_report_path)
                qc_report_url = object_store.public_url("raw-material-docs", qc_report_path, client=supabase)
                print("--> Sukses upload Laporan Pemeriksaan Aktual.")
            except Exception as e:
                print(f"Gagal upload Laporan Pemeriksaan Aktual: {e}")
                upload_errors.append("Laporan Pemeriksaan")

        # 4. Simpan record data lengkap ke tabel raw_material_batches
        batch_data = {
            "raw_material_id": raw_material_id,
            "perusahaan": perusahaan,
            "no_batch": no_batch.strip(),
            "supplier": supplier.strip(),
            "asal_negara": asal_negara.strip() if asal_negara else None,
            "nama_produsen": nama_produsen.strip() if nama_produsen else None,
            "harga_per_kg": harga_per_kg,
            "tanggal_terima_sampel": tanggal_terima_sampel,
            "tanggal_sampling": tanggal_sampling if tanggal_sampling else None,
            "tanggal_ed": tanggal_ed,
            "kesimpulan": kesimpulan,
            "keterangan": keterangan.strip() if keterangan else None,
            "qc_signer": qc_signer.strip() if qc_signer else None,
            "qa_signer": qa_signer.strip() if qa_signer else None,
            "hasil_pemerian": "-",
            "qc_results": parsed_qc if isinstance(parsed_qc, list) else [],
            "quantity": quantity,
            "quantity_unit": quantity_unit,
            "coa_file_url": coa_url,
            "halal_batch_file_url": halal_url,
            "qc_report_file_url": qc_report_url
        }
        # Backward-compat (langkah 6): kolom mengetahui_signer baru ada setelah
        # migration/012 dijalankan. Bila nilai kosong, kunci tidak disertakan
        # sehingga kode tetap bisa menyimpan batch sebelum SQL dijalankan.
        if mengetahui_signer and mengetahui_signer.strip():
            batch_data["mengetahui_signer"] = mengetahui_signer.strip()
        # Bila kolom sudah ada tetapi nilai kosong, payload tanpa kunci di atas
        # sudah cukup (NULL default); tidak perlu mengirim None eksplisit.

        try:
            ins_resp = supabase.table("raw_material_batches").insert(batch_data).execute()
            inserted = (ins_resp.data or [None])[0]
            batch_id = (inserted or {}).get("id") if isinstance(inserted, dict) else None
            print("--> Data Batch berhasil masuk ke Database!")
        except Exception as e:
            print(f"Gagal insert ke DB: {e}")
            klasifikasi = _klasifikasi_kegagalan_db(e)
            if klasifikasi == KEGAGALAN_PASTI_DITOLAK:
                # Server menolak permintaan: tulisan tidak terjadi, jadi objek
                # yang barusan diunggah jadi yatim dan BOLEH dihapus (HANYA
                # objek yang dibuat operasi ini - path-nya unik per operasi,
                # file milik batch lain tidak boleh disentuh).
                cleanup_ok, cleanup_failed = _cleanup_uploaded_objects(uploaded_paths)
                if cleanup_ok:
                    pesan = (
                        f"Gagal menyimpan batch '{no_batch.strip()}'. File yang sudah diunggah "
                        "sudah dihapus, silakan coba lagi."
                    )
                    catatan = (
                        "penyimpanan batch gagal di database; file yang diunggah sudah dibersihkan"
                    )
                else:
                    pesan = (
                        f"Gagal menyimpan batch '{no_batch.strip()}'. File yang sudah diunggah "
                        "juga gagal dihapus - administrator perlu memeriksa storage."
                    )
                    catatan = (
                        "penyimpanan batch gagal di database; file yang diunggah juga gagal dibersihkan "
                        f"({len(cleanup_failed)} objek) - admin harus memeriksa storage"
                    )
                log_activity(
                    # entity_id=None (bukan "-"): kolom activity_logs.entity_id
                    # bertipe uuid, jadi "-" gagal di-cast dan baris audit ini
                    # tidak akan pernah tersimpan.
                    current_user, "create", "raw_material_batch", None,
                    f"Batch {no_batch.strip()}",
                    changes=[{"field": "Batch", "note": catatan}],
                    request=request, outcome="failed",
                )
                response = RedirectResponse(url="/raw-materials", status_code=303)
                set_flash_cookie(response, "error_msg", pesan)
                return response
            # --- KEGAGALAN AMBIGU: respons database hilang --------------------
            # Tulisan mungkin sudah tersimpan di server, jadi objek yang baru
            # diunggah TIDAK boleh dihapus. Rekonsiliasi dulu: kalau URL baru
            # ditemukan, datanya memang tersimpan; kalau tidak, hasilnya
            # belum pasti dan file tetap dipertahankan untuk rekonsiliasi
            # manual oleh administrator.
            hasil_ambigu = _rekonsiliasi_setelah_gagal(
                batch_data,
                uploaded_paths,
                pesan_tersimpan=(
                    f"Batch '{no_batch.strip()}' tersimpan, tapi respons server tidak "
                    "diterima. File yang diunggah dipertahankan."
                ),
                pesan_belum_pasti=(
                    f"Belum bisa dipastikan apakah batch '{no_batch.strip()}' tersimpan. "
                    "File yang diunggah sengaja dipertahankan; administrator perlu "
                    "memeriksa storage."
                ),
            )
            return _balas_gagal_ambigu(
                log_activity, current_user, request,
                action="create",
                entity_type="raw_material_batch",
                entity_id=None,
                entity_label=f"Batch {no_batch.strip()}",
                field_label="Batch",
                hasil=hasil_ambigu,
                redirect_url="/raw-materials",
            )

        # Batch tersimpan. Kalau ada file yang gagal diunggah, hasilnya sukses
        # sebagian: baris batch-nya SUDAH ditulis, jadi outcome tetap "success"
        # dan file yang gagal disebut di `changes`. Outcome "failed" dipakai
        # hanya kalau baris batch-nya sendiri gagal ditulis.
        audit_changes = []
        nama_produk = (rm_parent_row or {}).get("nama_dagang") or raw_material_id
        batch_label = f"Batch '{no_batch.strip()}' untuk {nama_produk}"
        if upload_errors:
            audit_changes.append({
                "field": "File",
                "note": "baris batch berhasil disimpan, tetapi file "
                        + ", ".join(upload_errors)
                        + " gagal diunggah. Detail teknis ada di log server.",
            })
            pesan = (
                f"Batch '{no_batch.strip()}' untuk {nama_produk} tersimpan, tetapi file "
                + ", ".join(upload_errors)
                + " gagal diunggah."
            )
            peringatan = (
                "File " + ", ".join(upload_errors)
                + " gagal diunggah. Silakan unggah ulang lewat menu upload cepat."
            )
        else:
            pesan = f"Batch '{no_batch.strip()}' untuk {nama_produk} berhasil ditambahkan."
            peringatan = ""

        log_activity(
            current_user, "create", "raw_material_batch", batch_id,
            batch_label,
            changes=audit_changes or None, request=request,
            outcome="success",
        )

        # Redirect balik ke halaman utama bahan baku
        response = RedirectResponse(url="/raw-materials", status_code=303)
        set_flash_cookie(response, "success_msg", pesan)
        if peringatan:
            set_flash_cookie(response, "warning_msg", peringatan)
        return response

    @app.post("/raw-materials/batches/edit/{batch_id}")
    async def edit_material_batch(
        request: Request,
        batch_id: str,
        no_batch: str = Form(...),
        supplier: str = Form(...),
        tanggal_terima_sampel: str = Form(...),
        tanggal_ed: str = Form(...),
        kesimpulan: str = Form(...),
        asal_negara: str = Form(None),
        nama_produsen: str = Form(None),
        coa_file: UploadFile = File(None),
        halal_file: UploadFile = File(None),
        qc_report_file: UploadFile = File(None),
        quantity: float = Form(None),
        quantity_unit: str = Form(None),
        keterangan: str = Form(None),
        current_user: dict = Depends(get_current_user)
    ):
        no_batch = clean_visible_text(no_batch) or ""
        supplier = clean_visible_text(supplier) or ""
        nama_produsen = clean_visible_text(nama_produsen)

        clean_batch = "".join(c for c in no_batch if c.isalnum() or c in ('-', '_')).strip()
        # Sufiks unik per operasi (lihat add_material_batch): upload baru tidak
        # boleh menimpa file lama, dan objek yang baru dibuat aman dihapus
        # kalau UPDATE ke database gagal.
        upload_uid = uuid4().hex[:8]

        update_data = {
            "no_batch": no_batch.strip(),
            "supplier": supplier.strip(),
            "tanggal_terima_sampel": tanggal_terima_sampel,
            "tanggal_ed": tanggal_ed,
            "kesimpulan": kesimpulan,
            "asal_negara": asal_negara.strip() if asal_negara else None,
            "quantity": quantity,
            "quantity_unit": quantity_unit,
            "keterangan": keterangan.strip() if keterangan else None
        }

        # --- Baca batch SEBELUM mengunggah apa pun -------------------------
        # .limit(1) (bukan .single()) supaya batch yang tidak ada tidak
        # melempar error -> ditolak sendiri dengan pesan yang jelas, dan
        # tidak ada file terunggah yang jadi yatim.
        pre_resp = supabase.table("raw_material_batches").select(
            "id, no_batch, coa_file_url, halal_batch_file_url, qc_report_file_url, "
            "perusahaan, raw_materials(perusahaan)"
        ).eq("id", batch_id).limit(1).execute()
        batch_row = (pre_resp.data or [None])[0]
        if not batch_row:
            log_activity(
                current_user, "edit", "raw_material_batch", batch_id,
                f"Update batch {no_batch.strip()}",
                changes=[{"field": "Batch",
                          "note": "batch tidak ditemukan; tidak ada perubahan yang disimpan"}],
                request=request, outcome="rejected",
            )
            response = RedirectResponse(url="/raw-materials?tab=batch-tab", status_code=303)
            set_flash_cookie(response, "error_msg", "Batch tidak ditemukan. Perubahan tidak disimpan.")
            return response

        # SEC-02: guard sebelum upload/update. Tenant batch = kolom perusahaan
        # batch itu sendiri DAN bahan baku induknya; keduanya diuji helper
        # (baris tanpa perusahaan = fail-open disengaja, katalog lama tetap bisa).
        _rm_parent_edit = batch_row.get("raw_materials")
        if isinstance(_rm_parent_edit, list):
            _rm_parent_edit = _rm_parent_edit[0] if _rm_parent_edit else None
        _edit_rejected = (not assert_same_tenant(current_user, batch_row)) or (
            isinstance(_rm_parent_edit, dict)
            and not assert_same_tenant(current_user, _rm_parent_edit)
        )
        if _edit_rejected:
            log_activity(
                current_user, "edit", "raw_material_batch", batch_id,
                f"Update batch {no_batch.strip()}",
                changes=[{"field": "perusahaan", "note": "ditolak: batch/bahan baku induk bukan milik perusahaan"}],
                request=request, outcome="rejected",
            )
            raise HTTPException(status_code=403, detail="Akses ditolak! Batch bukan milik perusahaan Anda.")

        # URL dokumen LAMA -> dipakai nanti untuk menghapus objek yang
        # digantikan, kalau objek itu memang tidak dirujuk baris lain.
        old_doc_urls = {
            "coa_file_url": batch_row.get("coa_file_url"),
            "halal_batch_file_url": batch_row.get("halal_batch_file_url"),
            "qc_report_file_url": batch_row.get("qc_report_file_url"),
        }

        uploaded_paths: list = []   # objek yang dibuat operasi ini saja
        upload_errors: list = []    # nama dokumen yang gagal diunggah

        # 2. Update Files if provided
        if coa_file and coa_file.filename:
            try:
                coa_bytes = await coa_file.read()
                _err = validate_pdf_bytes(coa_bytes, "File CoA")
                if _err:
                    raise ValueError(_err)
                coa_path = f"coa/coa_{clean_batch}_{upload_uid}.pdf"
                object_store.upload_pdf("raw-material-docs", coa_path, coa_bytes, client=supabase)
                uploaded_paths.append(coa_path)
                update_data["coa_file_url"] = object_store.public_url("raw-material-docs", coa_path, client=supabase)
            except Exception as e:
                print(f"Gagal update CoA: {e}")
                upload_errors.append("CoA")

        if halal_file and halal_file.filename:
            try:
                halal_bytes = await halal_file.read()
                _err = validate_pdf_bytes(halal_bytes, "File Halal")
                if _err:
                    raise ValueError(_err)
                halal_path = f"halal/halal_{clean_batch}_{upload_uid}.pdf"
                object_store.upload_pdf("raw-material-docs", halal_path, halal_bytes, client=supabase)
                uploaded_paths.append(halal_path)
                update_data["halal_batch_file_url"] = object_store.public_url("raw-material-docs", halal_path, client=supabase)
            except Exception as e:
                print(f"Gagal update Halal: {e}")
                upload_errors.append("Halal")

        if qc_report_file and qc_report_file.filename:
            try:
                qc_report_bytes = await qc_report_file.read()
                _err = validate_pdf_bytes(qc_report_bytes, "File Laporan Pemeriksaan")
                if _err:
                    raise ValueError(_err)
                qc_report_path = f"qc-reports/qcreport_{clean_batch}_{upload_uid}.pdf"
                object_store.upload_pdf("raw-material-docs", qc_report_path, qc_report_bytes, client=supabase)
                uploaded_paths.append(qc_report_path)
                update_data["qc_report_file_url"] = object_store.public_url("raw-material-docs", qc_report_path, client=supabase)
            except Exception as e:
                print(f"Gagal update QC Report: {e}")
                upload_errors.append("Laporan Pemeriksaan")

        # 3. Simpan perubahan ke database. Audit log TIDAK lagi ditulis di
        #    dalam try yang sama, supaya kegagalan update tetap tercatat sebagai
        #    kegagalan (bukan hilang tanpa jejak).
        #    .select("id") dipakai supaya PostgREST mengembalikan baris yang
        #    terpengaruh: UPDATE tanpa baris yang cocok TIDAK melempar error,
        #    jadi harus dicek sendiri (batch hilang / terhapus di antara
        #    pre-read dan update). Kalau tidak ada baris yang terpengaruh,
        #    exception sentinel dilempar supaya ikut ditangani sebagai
        #    kegagalan - bukan dilaporkan sukses.
        try:
            upd_resp = (
                supabase.table("raw_material_batches").update(update_data)
                .eq("id", batch_id)
                .select("id")
                .execute()
            )
            affected_rows = len(upd_resp.data or [])
            if not affected_rows:
                raise _BatchUpdateAffectedNoRow(
                    "tidak ada baris batch yang terpengaruh oleh update"
                )
        except Exception as e:
            if isinstance(e, _BatchUpdateAffectedNoRow):
                print(f"Update batch {batch_id} tidak menyentuh baris mana pun: {e}")
                # Tidak ada baris yang terpengaruh -> tulisan pasti tidak
                # terjadi, sama seperti penolakan server.
                klasifikasi = KEGAGALAN_PASTI_DITOLAK
                pesan_gagal = "Batch tidak ditemukan. Perubahan tidak disimpan."
                catatan_gagal = (
                    "batch tidak ditemukan atau terhapus saat perubahan disimpan"
                )
                suffix_pesan = " File yang sudah diunggah sudah dihapus."
            else:
                print(f"Gagal update batch: {e}")
                klasifikasi = _klasifikasi_kegagalan_db(e)
                pesan_gagal = f"Gagal menyimpan perubahan batch '{no_batch.strip()}'."
                catatan_gagal = "penyimpanan perubahan batch gagal di database"
                suffix_pesan = (
                    " File yang sudah diunggah sudah dihapus, silakan coba lagi."
                )
            if klasifikasi == KEGAGALAN_PASTI_DITOLAK:
                # Kegagalan pasti: tulisan tidak terjadi, jadi objek yang
                # barusan diunggah jadi yatim dan BOLEH dihapus (HANYA objek
                # yang dibuat operasi ini - path-nya unik per operasi).
                cleanup_ok, cleanup_failed = _cleanup_uploaded_objects(uploaded_paths)
                if cleanup_ok:
                    pesan = pesan_gagal + suffix_pesan
                    catatan = catatan_gagal + "; file yang diunggah sudah dibersihkan"
                else:
                    pesan = (
                        pesan_gagal + " File yang sudah diunggah juga gagal dihapus - "
                        "administrator perlu memeriksa storage."
                    )
                    catatan = (
                        catatan_gagal + "; file yang diunggah juga gagal dibersihkan "
                        f"({len(cleanup_failed)} objek) - admin harus memeriksa storage"
                    )
                log_activity(
                    current_user, "edit", "raw_material_batch", batch_id,
                    f"Update batch {no_batch.strip()}",
                    changes=[{"field": "Batch", "note": catatan}],
                    request=request, outcome="failed",
                )
                response = RedirectResponse(url="/raw-materials?tab=batch-tab", status_code=303)
                set_flash_cookie(response, "error_msg", pesan)
                return response
            # --- KEGAGALAN AMBIGU: respons database hilang --------------------
            # Tulisan mungkin sudah tersimpan di server, jadi objek yang baru
            # diunggah TIDAK boleh dihapus. Rekonsiliasi dulu: kalau URL baru
            # ditemukan, datanya memang tersimpan; kalau tidak, hasilnya
            # belum pasti dan file tetap dipertahankan untuk rekonsiliasi
            # manual oleh administrator.
            hasil_ambigu = _rekonsiliasi_setelah_gagal(
                update_data,
                uploaded_paths,
                pesan_tersimpan=(
                    f"Perubahan batch '{no_batch.strip()}' tersimpan, tapi respons "
                    "server tidak diterima. File yang diunggah dipertahankan."
                ),
                pesan_belum_pasti=(
                    f"Belum bisa dipastikan apakah perubahan batch '{no_batch.strip()}' "
                    "tersimpan. File yang diunggah sengaja dipertahankan; administrator "
                    "perlu memeriksa storage."
                ),
            )
            return _balas_gagal_ambigu(
                log_activity, current_user, request,
                action="edit",
                entity_type="raw_material_batch",
                entity_id=batch_id,
                entity_label=f"Update batch {no_batch.strip()}",
                field_label="Batch",
                hasil=hasil_ambigu,
                redirect_url="/raw-materials?tab=batch-tab",
                old_doc_urls=old_doc_urls,
                new_doc_urls=update_data,
            )

        # Update berhasil -> file lama yang digantikan dibersihkan (hanya
        # kalau tidak dirujuk baris lain), lalu audit ditulis di sini
        # (di luar try database).
        cleanup_changes, cleanup_pesan = _cleanup_replaced_objects(batch_id, old_doc_urls, update_data)

        audit_changes = []
        if upload_errors:
            audit_changes.append({
                "field": "File",
                "note": "perubahan batch tersimpan, tetapi file "
                        + ", ".join(upload_errors)
                        + " gagal diunggah. Detail teknis ada di log server.",
            })
            pesan = (
                f"Perubahan batch '{no_batch.strip()}' tersimpan, tetapi file "
                + ", ".join(upload_errors)
                + " gagal diunggah."
            )
            peringatan = (
                "File " + ", ".join(upload_errors)
                + " gagal diunggah. Silakan unggah ulang lewat menu upload cepat."
            )
        else:
            pesan = f"Perubahan batch '{no_batch.strip()}' berhasil disimpan."
            peringatan = ""
        audit_changes.extend(cleanup_changes)
        if cleanup_pesan:
            peringatan = (peringatan + " " + " ".join(cleanup_pesan)).strip()

        log_activity(
            current_user, "edit", "raw_material_batch", batch_id,
            f"Update batch {no_batch.strip()}",
            changes=audit_changes or None, request=request,
            outcome="success",
        )

        response = RedirectResponse(url="/raw-materials?tab=batch-tab", status_code=303)
        set_flash_cookie(response, "success_msg", pesan)
        if peringatan:
            set_flash_cookie(response, "warning_msg", peringatan)
        return response

    @app.post("/raw-materials/batches/{batch_id}/quick-upload-doc")
    async def quick_upload_batch_doc(
        request: Request,
        batch_id: str,
        coa_file: UploadFile = File(None),
        halal_file: UploadFile = File(None),
        qc_report_file: UploadFile = File(None),
        current_user: dict = Depends(get_current_user)
    ):
        # Route ini CUMA nyentuh kolom file URL, tidak menyentuh field lain
        # (no_batch, supplier, tanggal, kesimpulan, dll) di baris batch tersebut.
        # .limit(1) (bukan .single()) supaya batch yang tidak ada tidak
        # melempar error -> ditolak dengan pesan yang jelas.
        batch_resp = supabase.table("raw_material_batches").select(
            "no_batch, coa_file_url, halal_batch_file_url, qc_report_file_url, "
            "perusahaan, raw_materials(nama_dagang, perusahaan)"
        ).eq("id", batch_id).limit(1).execute()
        batch_row = (batch_resp.data or [None])[0]
        if not batch_row:
            log_activity(
                current_user, "edit", "raw_material_batch", batch_id,
                "Upload cepat dokumen batch",
                changes=[{"field": "Dokumen",
                          "note": "batch tidak ditemukan; tidak ada dokumen yang diunggah"}],
                request=request, outcome="rejected",
            )
            response = RedirectResponse(url="/raw-materials?tab=docs-tab", status_code=303)
            set_flash_cookie(response, "error_msg", "Batch tidak ditemukan.")
            return response

        # SEC-02: guard sebelum upload storage apa pun. Tenant batch = kolom
        # perusahaan batch + bahan baku induknya (helper fail-open untuk baris
        # tanpa perusahaan).
        _rm_parent_qd = batch_row.get("raw_materials")
        if isinstance(_rm_parent_qd, list):
            _rm_parent_qd = _rm_parent_qd[0] if _rm_parent_qd else None
        _qd_rejected = (not assert_same_tenant(current_user, batch_row)) or (
            isinstance(_rm_parent_qd, dict)
            and not assert_same_tenant(current_user, _rm_parent_qd)
        )
        if _qd_rejected:
            log_activity(
                current_user, "edit", "raw_material_batch", batch_id,
                "Upload cepat dokumen batch",
                changes=[{"field": "perusahaan", "note": "ditolak: batch/bahan baku induk bukan milik perusahaan"}],
                request=request, outcome="rejected",
            )
            raise HTTPException(status_code=403, detail="Akses ditolak! Batch bukan milik perusahaan Anda.")

        no_batch = batch_row["no_batch"]
        # URL dokumen LAMA -> dipakai untuk menghapus objek yang digantikan,
        # kalau update-nya terkonfirmasi sukses dan objek itu tidak dirujuk
        # baris lain.
        old_doc_urls = {
            "coa_file_url": batch_row.get("coa_file_url"),
            "halal_batch_file_url": batch_row.get("halal_batch_file_url"),
            "qc_report_file_url": batch_row.get("qc_report_file_url"),
        }
        raw_material = batch_row.get("raw_materials")
        if isinstance(raw_material, list):
            raw_material = raw_material[0] if raw_material else None
        nama_bahan_baku = raw_material.get("nama_dagang") if isinstance(raw_material, dict) else None
        nama_bahan_baku = nama_bahan_baku or "Tanpa Master"
        clean_batch = "".join(c for c in no_batch if c.isalnum() or c in ("-", "_")).strip()

        # Apakah ada file yang benar-benar dipilih? File yang dipilih tapi
        # gagal validasi BUKAN sama dengan "tidak ada file yang dipilih" -
        # dua kasus ini harus dibedakan supaya pesannya jujur.
        files_selected = any(
            upload is not None and (getattr(upload, "filename", "") or "")
            for upload in (coa_file, halal_file, qc_report_file)
        )

        update_data = {}
        uploaded_documents = []
        uploaded_paths: list = []   # objek yang dibuat operasi ini saja
        upload_errors: list = []    # nama dokumen yang gagal diunggah
        # Sufiks unik per operasi: path file tidak boleh menimpa file lama
        # milik batch lain dengan nomor batch sama, dan objek yang baru dibuat
        # aman dihapus kalau penyimpanan ke database gagal.
        upload_uid = uuid4().hex[:8]

        if coa_file and coa_file.filename:
            try:
                coa_bytes = await coa_file.read()
                _err = validate_pdf_bytes(coa_bytes, "File CoA")
                if _err:
                    raise ValueError(_err)
                coa_path = f"coa/coa_{clean_batch}_{upload_uid}.pdf"
                object_store.upload_pdf("raw-material-docs", coa_path, coa_bytes, client=supabase)
                uploaded_paths.append(coa_path)
                update_data["coa_file_url"] = object_store.public_url("raw-material-docs", coa_path, client=supabase)
                uploaded_documents.append("CoA")
            except Exception as e:
                print(f"Gagal quick-upload CoA: {e}")
                upload_errors.append("CoA")

        if halal_file and halal_file.filename:
            try:
                halal_bytes = await halal_file.read()
                _err = validate_pdf_bytes(halal_bytes, "File Halal")
                if _err:
                    raise ValueError(_err)
                halal_path = f"halal/halal_{clean_batch}_{upload_uid}.pdf"
                object_store.upload_pdf("raw-material-docs", halal_path, halal_bytes, client=supabase)
                uploaded_paths.append(halal_path)
                update_data["halal_batch_file_url"] = object_store.public_url("raw-material-docs", halal_path, client=supabase)
                uploaded_documents.append("Halal")
            except Exception as e:
                print(f"Gagal quick-upload Halal: {e}")
                upload_errors.append("Halal")

        if qc_report_file and qc_report_file.filename:
            try:
                qc_report_bytes = await qc_report_file.read()
                _err = validate_pdf_bytes(qc_report_bytes, "File Laporan Pemeriksaan")
                if _err:
                    raise ValueError(_err)
                qc_report_path = f"qc-reports/qcreport_{clean_batch}_{upload_uid}.pdf"
                object_store.upload_pdf("raw-material-docs", qc_report_path, qc_report_bytes, client=supabase)
                uploaded_paths.append(qc_report_path)
                update_data["qc_report_file_url"] = object_store.public_url("raw-material-docs", qc_report_path, client=supabase)
                uploaded_documents.append("Catatan Pemeriksaan Bahan Baku")
            except Exception as e:
                print(f"Gagal quick-upload QC Report: {e}")
                upload_errors.append("Laporan Pemeriksaan")

        # Kasus 1: tidak ada file yang dipilih sama sekali.
        if not files_selected:
            log_activity(
                current_user, "edit", "raw_material_batch", batch_id,
                f"Upload cepat untuk bahan baku {nama_bahan_baku} - batch {no_batch}",
                changes=[{"field": "Dokumen",
                          "note": "tidak ada file yang dipilih; tidak ada dokumen yang diubah"}],
                request=request, outcome="rejected",
            )
            response = RedirectResponse(url="/raw-materials?tab=docs-tab", status_code=303)
            set_flash_cookie(response, "error_msg", "Tidak ada file yang dipilih.")
            return response

        # Kasus 2: file dipilih, tapi SEMUA gagal -> tidak ada dokumen yang
        # tersimpan. Bersihkan dulu objek yang sempat terunggah (biasanya
        # daftar ini kosong, tapi tetap aman dibersihkan).
        if not update_data:
            cleanup_ok, cleanup_failed = _cleanup_uploaded_objects(uploaded_paths)
            catatan = (
                "semua file gagal diunggah ("
                + ", ".join(upload_errors)
                + "); tidak ada dokumen yang tersimpan"
            )
            if not cleanup_ok:
                catatan += (
                    f"; file yang sempat terunggah juga gagal dibersihkan ({len(cleanup_failed)} objek)"
                )
            log_activity(
                current_user, "edit", "raw_material_batch", batch_id,
                f"Upload cepat untuk bahan baku {nama_bahan_baku} - batch {no_batch}",
                changes=[{"field": "Dokumen", "note": catatan}],
                request=request, outcome="failed",
            )
            response = RedirectResponse(url="/raw-materials?tab=docs-tab", status_code=303)
            set_flash_cookie(
                response,
                "error_msg",
                "Semua file gagal diunggah. Tidak ada dokumen yang tersimpan.",
            )
            return response

        # Kasus 3: ada dokumen yang berhasil tersimpan (mungkin sebagian
        # file gagal -> nanti dilaporkan lewat warning_msg).
        # .select("id") dipakai supaya PostgREST mengembalikan baris yang
        # terpengaruh: UPDATE tanpa baris yang cocok TIDAK melempar error,
        # jadi harus dicek sendiri (batch hilang / terhapus di antara
        # pre-read dan update). Kalau tidak ada baris yang terpengaruh,
        # exception sentinel dilempar supaya ikut ditangani sebagai
        # kegagalan - bukan dilaporkan sukses.
        try:
            upd_resp = (
                supabase.table("raw_material_batches").update(update_data)
                .eq("id", batch_id)
                .select("id")
                .execute()
            )
            affected_rows = len(upd_resp.data or [])
            if not affected_rows:
                raise _BatchUpdateAffectedNoRow(
                    "tidak ada baris batch yang terpengaruh oleh update"
                )
        except Exception as e:
            if isinstance(e, _BatchUpdateAffectedNoRow):
                print(f"Update batch {batch_id} tidak menyentuh baris mana pun: {e}")
                # Tidak ada baris yang terpengaruh -> tulisan pasti tidak
                # terjadi, sama seperti penolakan server.
                klasifikasi = KEGAGALAN_PASTI_DITOLAK
                pesan_dasar = "Batch tidak ditemukan. Perubahan tidak disimpan."
                catatan_dasar = (
                    "batch tidak ditemukan atau terhapus saat dokumen disimpan"
                )
                suffix_pesan = " File yang sudah diunggah sudah dihapus."
                pesan_bersih_gagal = (
                    " File yang sudah diunggah juga gagal dihapus - "
                    "administrator perlu memeriksa storage."
                )
            else:
                print(f"Gagal simpan quick-upload batch doc: {e}")
                klasifikasi = _klasifikasi_kegagalan_db(e)
                pesan_dasar = "Gagal menyimpan dokumen batch."
                catatan_dasar = "penyimpanan URL dokumen gagal di database"
                suffix_pesan = (
                    " File yang sudah diunggah sudah dihapus, silakan coba lagi."
                )
                pesan_bersih_gagal = (
                    " File yang sudah diunggah juga gagal dihapus - "
                    "administrator perlu memeriksa storage."
                )
            if klasifikasi == KEGAGALAN_PASTI_DITOLAK:
                # Kegagalan pasti: tulisan tidak terjadi, jadi objek yang
                # barusan diunggah jadi yatim dan BOLEH dihapus (HANYA
                # objek yang dibuat operasi ini - path-nya unik per operasi).
                cleanup_ok, cleanup_failed = _cleanup_uploaded_objects(uploaded_paths)
                if cleanup_ok:
                    pesan = pesan_dasar + suffix_pesan
                    catatan = catatan_dasar + "; file yang diunggah sudah dibersihkan"
                else:
                    pesan = pesan_dasar + pesan_bersih_gagal
                    catatan = (
                        catatan_dasar + "; file yang diunggah juga gagal dibersihkan "
                        f"({len(cleanup_failed)} objek) - admin harus memeriksa storage"
                    )
                log_activity(
                    current_user, "edit", "raw_material_batch", batch_id,
                    f"Upload cepat untuk bahan baku {nama_bahan_baku} - batch {no_batch}",
                    changes=[{"field": "Dokumen", "note": catatan}],
                    request=request, outcome="failed",
                )
                response = RedirectResponse(url="/raw-materials?tab=docs-tab", status_code=303)
                set_flash_cookie(response, "error_msg", pesan)
                return response
            # --- KEGAGALAN AMBIGU: respons database hilang --------------------
            # Tulisan mungkin sudah tersimpan di server, jadi objek yang baru
            # diunggah TIDAK boleh dihapus. Rekonsiliasi dulu: kalau URL baru
            # ditemukan, dokumennya memang tersimpan; kalau tidak, hasilnya
            # belum pasti dan file tetap dipertahankan untuk rekonsiliasi
            # manual oleh administrator.
            hasil_ambigu = _rekonsiliasi_setelah_gagal(
                update_data,
                uploaded_paths,
                pesan_tersimpan=(
                    f"Dokumen batch '{no_batch.strip()}' tersimpan, tapi respons server "
                    "tidak diterima. File yang diunggah dipertahankan."
                ),
                pesan_belum_pasti=(
                    f"Belum bisa dipastikan apakah dokumen batch '{no_batch.strip()}' "
                    "tersimpan. File yang diunggah sengaja dipertahankan; administrator "
                    "perlu memeriksa storage."
                ),
            )
            return _balas_gagal_ambigu(
                log_activity, current_user, request,
                action="edit",
                entity_type="raw_material_batch",
                entity_id=batch_id,
                entity_label=f"Upload cepat untuk bahan baku {nama_bahan_baku} - batch {no_batch}",
                field_label="Dokumen",
                hasil=hasil_ambigu,
                redirect_url="/raw-materials?tab=docs-tab",
                old_doc_urls=old_doc_urls,
                new_doc_urls=update_data,
            )

        # Update terkonfirmasi sukses -> objek lama yang digantikan dibersihkan
        # (hanya kalau tidak dirujuk baris lain). Hasil pembersihan ikut
        # masuk audit trail dan warning_msg, jadi masalah cleanup tidak hilang
        # diam-diam.
        cleanup_changes, cleanup_pesan = _cleanup_replaced_objects(
            batch_id, old_doc_urls, update_data
        )

        # Audit ditulis di luar try database supaya kegagalan tetap tercatat.
        # Baris batch SUDAH tersimpan, jadi outcome tetap "success"; file yang
        # gagal disebut di `changes` dan diperingatkan lewat warning_msg.
        audit_changes = []
        if upload_errors:
            audit_changes.append({
                "field": "Dokumen",
                "note": "dokumen tersimpan, tetapi file "
                        + ", ".join(upload_errors)
                        + " gagal diunggah. Detail teknis ada di log server.",
            })
        audit_changes.extend(cleanup_changes)
        document_list = ", ".join(uploaded_documents)
        log_activity(
            current_user, "edit", "raw_material_batch", batch_id,
            f"Upload cepat {document_list} untuk bahan baku {nama_bahan_baku} - batch {no_batch}",
            changes=audit_changes or None, request=request,
            outcome="success",
        )
        response = RedirectResponse(url="/raw-materials?tab=docs-tab", status_code=303)
        if upload_errors:
            set_flash_cookie(response, "success_msg", f"Batch '{no_batch.strip()}' tersimpan.")
        else:
            set_flash_cookie(response, "success_msg", "Dokumen berhasil diupload.")
        if upload_errors or cleanup_pesan:
            set_flash_cookie(
                response,
                "warning_msg",
                " ".join(
                    [
                        (
                            "File " + ", ".join(upload_errors)
                            + " gagal diunggah. Silakan unggah ulang."
                            if upload_errors else ""
                        ),
                        (
                            f"Batch '{no_batch.strip()}': " + " ".join(cleanup_pesan)
                            if cleanup_pesan else ""
                        ),
                    ]
                ).strip(),
            )
        return response

    # ==================== ED MANAGEMENT ENDPOINTS ====================
    @app.post("/raw-materials/batches/acc-dipakai")
    @offload_blocking
    def acc_dipakai_batch(
        request: Request,
        batch_id: str = Form(...),
        new_expiry_date: str = Form(...),
        new_status_ed: str = Form("ACC Dipakai"),
        catatan_qc: str = Form(...),
        current_user: dict = Depends(get_current_user)
    ):
        """ACC Dipakai - Perpanjang ED (Retest Passed)"""
        from datetime import datetime
        from zoneinfo import ZoneInfo

        WIB = ZoneInfo("Asia/Jakarta")
        now = datetime.now(WIB)

        try:
            # SEC-02: baca baris batch + bahan baku induk SEBELUM update (rute
            # ini dulu langsung UPDATE tanpa baca). Batch tidak ditemukan ->
            # helper lolos dan update tetap no-op seperti perilaku lama.
            ed_guard_resp = supabase.table("raw_material_batches").select(
                "id, perusahaan, raw_materials(perusahaan)"
            ).eq("id", batch_id).limit(1).execute()
            ed_batch_row = (ed_guard_resp.data or [None])[0]
            _rm_parent_ed = (ed_batch_row or {}).get("raw_materials")
            if isinstance(_rm_parent_ed, list):
                _rm_parent_ed = _rm_parent_ed[0] if _rm_parent_ed else None
            _ed_rejected = ed_batch_row and (
                (not assert_same_tenant(current_user, ed_batch_row)) or (
                    isinstance(_rm_parent_ed, dict)
                    and not assert_same_tenant(current_user, _rm_parent_ed)
                )
            )
            if _ed_rejected:
                log_activity(
                    current_user, "acc_dipakai", "raw_material_batch", batch_id,
                    f"ED diperpanjang ke {new_expiry_date}",
                    changes=[{"field": "perusahaan", "note": "ditolak: batch/bahan baku induk bukan milik perusahaan"}],
                    request=request, outcome="rejected",
                )
                raise HTTPException(status_code=403, detail="Akses ditolak! Batch bukan milik perusahaan Anda.")

            # Update batch with new ED, status, and QC notes
            update_data = {
                "tanggal_ed": new_expiry_date,
                "status_ed": new_status_ed,
                "catatan_qc": catatan_qc,
                "tanggal_acc_qc": now.isoformat()
            }

            supabase.table("raw_material_batches").update(update_data).eq("id", batch_id).execute()

            log_activity(current_user, "acc_dipakai", "raw_material_batch", batch_id, f"ED diperpanjang ke {new_expiry_date}",
                           request=request)

            response = RedirectResponse(url="/raw-materials?tab=ed-tab", status_code=303)
            set_flash_cookie(response, "success_msg", f"ACC Dipakai berhasil disimpan. ED baru: {new_expiry_date}")
            return response

        except HTTPException:
            # Guard tenant (403) jangan sampai tertelan dan dilaporkan sebagai
            # "gagal menyimpan" generik (pola BE-06 di login).
            raise
        except Exception as e:
            print(f"Gagal ACC Dipakai: {e}")
            response = RedirectResponse(url="/raw-materials?tab=ed-tab", status_code=303)
            set_flash_cookie(response, "error_msg", "Gagal menyimpan ACC Dipakai. Silakan coba lagi atau hubungi admin.")
            return response

    @app.post("/raw-materials/batches/acc-dimusnahkan")
    @offload_blocking
    def acc_dimusnahkan_batch(
        request: Request,
        batch_id: str = Form(...),
        catatan_qc: str = Form(...),
        current_user: dict = Depends(get_current_user)
    ):
        """ACC Dimusnahkan - Dispose batch"""
        from datetime import datetime
        from zoneinfo import ZoneInfo

        WIB = ZoneInfo("Asia/Jakarta")
        now = datetime.now(WIB)

        try:
            # SEC-02: baca baris batch + bahan baku induk SEBELUM update (rute
            # ini dulu langsung UPDATE tanpa baca). Batch tidak ditemukan ->
            # helper lolos dan update tetap no-op seperti perilaku lama.
            disp_guard_resp = supabase.table("raw_material_batches").select(
                "id, perusahaan, raw_materials(perusahaan)"
            ).eq("id", batch_id).limit(1).execute()
            disp_batch_row = (disp_guard_resp.data or [None])[0]
            _rm_parent_disp = (disp_batch_row or {}).get("raw_materials")
            if isinstance(_rm_parent_disp, list):
                _rm_parent_disp = _rm_parent_disp[0] if _rm_parent_disp else None
            _disp_rejected = disp_batch_row and (
                (not assert_same_tenant(current_user, disp_batch_row)) or (
                    isinstance(_rm_parent_disp, dict)
                    and not assert_same_tenant(current_user, _rm_parent_disp)
                )
            )
            if _disp_rejected:
                log_activity(
                    current_user, "acc_dimusnahkan", "raw_material_batch", batch_id,
                    "Batch dimusnahkan (dispose)",
                    changes=[{"field": "perusahaan", "note": "ditolak: batch/bahan baku induk bukan milik perusahaan"}],
                    request=request, outcome="rejected",
                )
                raise HTTPException(status_code=403, detail="Akses ditolak! Batch bukan milik perusahaan Anda.")

            # Update batch: status = Dimusnahkan, stok = 0, save QC notes and timestamp
            update_data = {
                "status_ed": "Dimusnahkan",
                "catatan_qc": catatan_qc,
                "tanggal_acc_qc": now.isoformat(),
                # Note: If there's a quantity/stock column, set it to 0
                # "qty": 0  # Uncomment if you have a qty column
            }

            supabase.table("raw_material_batches").update(update_data).eq("id", batch_id).execute()

            log_activity(current_user, "acc_dimusnahkan", "raw_material_batch", batch_id, "Batch dimusnahkan (dispose)",
                           request=request)

            response = RedirectResponse(url="/raw-materials?tab=ed-tab", status_code=303)
            set_flash_cookie(response, "success_msg", "Batch berhasil dimusnahkan (ACC Dimusnahkan).")
            return response

        except HTTPException:
            # Guard tenant (403) jangan tertelan sebagai "gagal memusnahkan".
            raise
        except Exception as e:
            print(f"Gagal ACC Dimusnahkan: {e}")
            response = RedirectResponse(url="/raw-materials?tab=ed-tab", status_code=303)
            set_flash_cookie(response, "error_msg", "Gagal memusnahkan batch. Silakan coba lagi atau hubungi admin.")
            return response
