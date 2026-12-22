"""Generate otomatis laporan monitoring efek samping (cosmetovigilance) per produk."""
from __future__ import annotations

import io
import logging
import os
import re
from datetime import date, datetime, timezone
from typing import List
from uuid import uuid4
from zoneinfo import ZoneInfo

import httpx
from fastapi import Depends, Form, Request
from fastapi.responses import RedirectResponse

from app import object_store
from app.file_validation import MAX_PDF_SIZE
from app.flash_cookie import set_flash_cookie
from app.safe_fetch import fetch_storage_bytes
from app.security import assert_same_tenant

logger = logging.getLogger(__name__)
_EFEK_PERIOD_RE = re.compile(r"([0-9]{4})\s*-\s*H([12])", re.IGNORECASE)
EFEK_PDF_URL = "monitoring_efek_samping_file_url"
EFEK_PERIOD = "last_efek_samping_period"
_EFEK_BUCKET = "raw-material-docs"
EFEK_CONFLICT = "Laporan sudah berubah. Periksa PDF dan periode terbaru, lalu coba lagi."
_PDF_LIMIT_MESSAGE = "PDF gabungan melebihi 10 MB. Kompres PDF dan unggah ulang sebelum melanjutkan."
_REPLACE_PDF = " Unggah PDF pengganti atau hapus laporan sebelum melanjutkan."
APT_SIGNATURE_URI = "/static/images/apt.png"
WIB = ZoneInfo("Asia/Jakarta")

_BULAN_ID = {
    1: "Januari", 2: "Februari", 3: "Maret", 4: "April",
    5: "Mei", 6: "Juni", 7: "Juli", 8: "Agustus",
    9: "September", 10: "Oktober", 11: "November", 12: "Desember",
}


def _format_sign_date_id(value: date) -> str:
    """Tanggal TTD gaya referensi: '03 Januari 2026' (hari 2 digit)."""
    try:
        return f"{value.day:02d} {_BULAN_ID[value.month]} {value.year}"
    except Exception:
        return str(value)

def _current_efek_semester(now: datetime | None = None) -> tuple[int, int]:
    now = datetime.now(timezone.utc) if now is None else now
    now = now.astimezone(WIB)
    half = 1 if now.month <= 6 else 2
    return now.year, half


def _format_efek_period(year: int, half: int) -> str:
    return f"{year:04d}-H{half}"


def _parse_efek_period(text: str | None) -> tuple[int, int] | None:
    match = _EFEK_PERIOD_RE.fullmatch((text or "").strip())
    if not match:
        return None
    year, half = map(int, match.groups())
    return (year, half) if 1 <= year <= 9998 else None


def _parse_efek_form_period(year: str, half: str) -> tuple[int, int] | None:
    if half not in {"1", "2"} or not re.fullmatch(r"[0-9]{4}", year):
        return None
    return _parse_efek_period(f"{year}-H{half}")


def _next_efek_semester(period: tuple[int, int]) -> tuple[int, int]:
    year, half = period
    if half == 1:
        return year, 2
    return year + 1, 1


def _efek_period_label(year: int, half: int) -> str:
    if half == 1:
        return f"Januari - Juni {year}"
    return f"Juli - Desember {year}"


def _efek_period_range(year: int, half: int) -> tuple[date, date]:
    if half == 1:
        return date(year, 1, 1), date(year, 6, 30)
    return date(year, 7, 1), date(year, 12, 31)


def _efek_signature_date(year: int, half: int) -> date:
    if half == 1:
        return date(year, 7, 3)
    return date(year + 1, 1, 3)

def _apt_signature_uri() -> str | None:
    local = os.path.join("app", "static", "images", "apt.png")
    if not os.path.isfile(local):
        return None
    try:
        import base64
        with open(local, "rb") as f:
            data = base64.b64encode(f.read()).decode("ascii")
        return f"data:image/png;base64,{data}"
    except Exception as e:
        print(f"[EFEK SAMPING] Gagal encode TTD apt.png: {e}")
        return APT_SIGNATURE_URI


def _efek_history(product: dict) -> tuple[bool, tuple[int, int] | None]:
    has_pdf = bool((product.get(EFEK_PDF_URL) or "").strip())
    return has_pdf, _parse_efek_period(product.get(EFEK_PERIOD)) if has_pdf else None


def _efek_samping_meta(product: dict) -> dict:
    has_pdf, last = _efek_history(product or {})
    current = _current_efek_semester()
    next_period = _next_efek_semester(last) if last else None
    cannot_generate_yet = next_period is not None and next_period > current
    return {
        "has_pdf": has_pdf,
        "last": _format_efek_period(*last) if last else None,
        "last_label": _efek_period_label(*last) if last else None,
        "record_year": (last or current)[0],
        "record_half": (last or current)[1],
        "next_label": _efek_period_label(*next_period) if next_period else None,
        "next_year": next_period[0] if next_period else None,
        "next_half": next_period[1] if next_period else None,
        "available_on": _format_sign_date_id(_efek_period_range(*next_period)[0])
        if cannot_generate_yet else None,
        "current_year": current[0],
        "current_half": current[1],
    }


def _generation_period_error(product, period, current) -> str | None:
    if period > current:
        return "Semester mendatang belum bisa dibuat."
    has_pdf, last = _efek_history(product)
    if has_pdf and not last:
        return "Catat periode terakhir pada PDF sebelum membuat laporan berikutnya."
    if last and period <= last:
        return "Periode tersebut sudah tercatat. Periksa periode terakhir di Bab 4."
    if last and period != _next_efek_semester(last):
        return f"Pilih semester berikutnya, {_efek_period_label(*_next_efek_semester(last))}."
    return None


def conditional_efek_samping_update(supabase, product, payload, extra_fields: tuple = ()) -> bool:
    query = (
        supabase.table("products").update(payload).eq("id", product["id"])
        .eq("is_deleted", False)
    )
    for field in (EFEK_PDF_URL, EFEK_PERIOD, "perusahaan", *extra_fields):
        old_value = product.get(field)
        query = query.is_(field, None) if old_value is None else query.eq(field, old_value)
    return len(query.execute().data) == 1


def _remove_efek_object(supabase, path) -> bool:
    try:
        result = object_store.remove_from_all_backends(_EFEK_BUCKET, path, client=supabase)
        if not object_store.failed_backends(result):
            return True
    except Exception:
        pass
    logger.warning("Pembersihan objek laporan efek samping gagal (%s)", path)
    return False


def remove_efek_samping_pdf(supabase, product) -> bool:
    url = product.get(EFEK_PDF_URL)
    if not url:
        return True
    bucket, path = object_store.parse_storage_url(url.strip())
    prefix = f"products/{product['id']}/"
    relative_path = path.removeprefix(prefix) if path and path.startswith(prefix) else ""
    if bucket != _EFEK_BUCKET or not relative_path or relative_path.startswith("/"):
        return True
    if ".." in relative_path.split("/") or "\\" in relative_path:
        return True
    return _remove_efek_object(supabase, path)


def upload_efek_samping_pdf(supabase, product_id, pdf) -> tuple[str, str]:
    path = f"products/{product_id}/monitoring_efek_samping_{uuid4().hex}.pdf"
    url = object_store.public_url(_EFEK_BUCKET, path, client=supabase)
    try:
        object_store.upload_pdf(_EFEK_BUCKET, path, pdf, upsert=False, client=supabase)
    except Exception:
        _remove_efek_object(supabase, path)
        raise
    return path, url


def publish_efek_samping_pdf(supabase, product, payload, new_path, extra_fields: tuple = ()) -> bool:
    try:
        updated = conditional_efek_samping_update(supabase, product, payload, extra_fields)
    except Exception:
        # Respons DB yang hilang tidak membuktikan update gagal.
        # Pertahankan objek sampai statusnya terkonfirmasi.
        logger.warning("Status penyimpanan objek laporan efek samping belum terkonfirmasi (%s)", new_path)
        raise
    if updated:
        remove_efek_samping_pdf(supabase, product)
    else:
        _remove_efek_object(supabase, new_path)
    return updated


class _EfekPdfError(ValueError):
    pass


class _BoundedPdfBuffer(io.BytesIO):
    def write(self, data):
        if self.tell() + len(data) > MAX_PDF_SIZE:
            raise _EfekPdfError(_PDF_LIMIT_MESSAGE)
        return super().write(data)


async def _merge_efek_pdfs(existing_url, new_pdf) -> bytes:
    from pypdf import PdfReader, PdfWriter

    writer = PdfWriter()
    if existing_url:
        try:
            async with httpx.AsyncClient() as client:
                old_pdf = await fetch_storage_bytes(
                    client, existing_url, label="monitoring_efek_samping",
                    timeout=30.0, max_bytes=MAX_PDF_SIZE,
                )
        except Exception:
            old_pdf = None
        if old_pdf is None:
            raise _EfekPdfError(
                "PDF lama gagal diunduh atau melebihi batas 10 MB." + _REPLACE_PDF
            )
        if len(old_pdf) > MAX_PDF_SIZE:
            raise _EfekPdfError(_PDF_LIMIT_MESSAGE)
        try:
            reader = PdfReader(io.BytesIO(old_pdf), strict=True)
            if reader.is_encrypted:
                raise _EfekPdfError("PDF lama terenkripsi." + _REPLACE_PDF)
            if not reader.pages:
                raise ValueError("PDF tanpa halaman")
            for page in reader.pages:
                writer.add_page(page)
        except _EfekPdfError:
            raise
        except Exception as exc:
            raise _EfekPdfError("PDF lama rusak atau tidak dapat dibaca." + _REPLACE_PDF) from exc
    if len(new_pdf) > MAX_PDF_SIZE:
        raise _EfekPdfError(_PDF_LIMIT_MESSAGE)
    for page in PdfReader(io.BytesIO(new_pdf)).pages:
        writer.add_page(page)
    with _BoundedPdfBuffer() as output:
        writer.write(output)
        return output.getvalue()


def _collect_efek_kasus_rows(
    kasus_nama,
    kasus_jenis_kelamin,
    kasus_usia,
    kasus_jenis_efek,
    kasus_manifestasi,
    kasus_tanggal,
    format_date_id,
) -> list[dict]:
    names = kasus_nama or []
    genders = kasus_jenis_kelamin or []
    ages = kasus_usia or []
    effects = kasus_jenis_efek or []
    manifests = kasus_manifestasi or []
    dates = kasus_tanggal or []
    n = max(len(names), len(genders), len(ages), len(effects), len(manifests), len(dates), 0)
    rows = []
    for i in range(n):
        def _at(seq, idx):
            if idx >= len(seq) or seq[idx] is None:
                return ""
            return str(seq[idx]).strip()
        nama = _at(names, i)
        gender = _at(genders, i)
        usia = _at(ages, i)
        jenis = _at(effects, i)
        manif = _at(manifests, i)
        tgl = _at(dates, i)
        if not any((nama, gender, usia, jenis, manif, tgl)):
            continue
        if tgl:
            tgl = format_date_id(tgl)
        rows.append({
            "nama": nama or "-",
            "jenis_kelamin": gender or "-",
            "usia": usia or "-",
            "jenis_efek": jenis or "-",
            "manifestasi": manif or "-",
            "tanggal_mulai": tgl or "-",
        })
    return rows


def _bab4_redirect(product_id, message, category="success_msg"):
    response = RedirectResponse(url=f"/products/{product_id}/edit?tab=bab4", status_code=303)
    set_flash_cookie(response, category, message)
    return response


def _read_efek_product(supabase, product_id):
    try:
        return (
            supabase.table("products").select("*").eq("id", product_id)
            .eq("is_deleted", False).single().execute().data
        )
    except Exception:
        logger.warning("Gagal membaca produk untuk laporan efek samping")
        return None


def _period_change(product, new_period):
    return {"field": "Periode terakhir efek samping", "old": product.get(EFEK_PERIOD), "new": new_period}


def _audit_pdf_url(url: str | None) -> str | None:
    # Query dan fragmen dapat memuat token akses pada URL lama.
    return url.split("?", 1)[0].split("#", 1)[0] if url else None


def _log_efek_action(log_activity, request, user, action, product, changes=None, *, outcome="success"):
    log_activity(
        user, action, "product", product["id"], product.get("nama_produk") or product["id"],
        changes, request=request, outcome=outcome,
    )


def delete_efek_samping_report(request, product_id, current_user, *, supabase, log_activity):
    product = _read_efek_product(supabase, product_id)
    if not product:
        return _bab4_redirect(product_id, "Produk tidak ditemukan.", "error_msg")
    if not assert_same_tenant(current_user, product):
        _log_efek_action(log_activity, request, current_user, "delete", product, outcome="rejected")
        return _bab4_redirect(product_id, "Akses ditolak! Produk bukan milik perusahaan Anda.", "error_msg")

    try:
        updated = conditional_efek_samping_update(
            supabase, product, {EFEK_PDF_URL: None, EFEK_PERIOD: None}
        )
    except Exception:
        logger.warning("Gagal mereset laporan efek samping")
        return _bab4_redirect(product_id, "Gagal menghapus laporan. Silakan coba lagi.", "error_msg")
    if not updated:
        return _bab4_redirect(product_id, EFEK_CONFLICT, "error_msg")

    removed = remove_efek_samping_pdf(supabase, product)
    _log_efek_action(
        log_activity, request, current_user, "delete", product,
        [_period_change(product, None), {"field": "Laporan Monitoring Efek Samping", "note": "File dilepas"}],
        outcome="success" if removed else "failed",
    )
    if not removed:
        return _bab4_redirect(
            product_id, "Laporan dilepas dari produk, tetapi objek di storage gagal dihapus.", "warning_msg"
        )
    return _bab4_redirect(product_id, "Laporan monitoring efek samping berhasil dihapus.")


def register_efek_samping_routes(
    app,
    *,
    get_current_user,
    templates,
    supabase,
    get_company_info,
    format_date_id,
    log_activity,
    pdf_link_callback,
):
    @app.post("/products/{product_id}/monitoring-efek-samping/generate")
    async def generate_monitoring_efek_samping(
        request: Request,
        product_id: str,
        ada_kasus: str = Form("0"),
        kasus_nama: List[str] = Form(None),
        kasus_jenis_kelamin: List[str] = Form(None),
        kasus_usia: List[str] = Form(None),
        kasus_jenis_efek: List[str] = Form(None),
        kasus_manifestasi: List[str] = Form(None),
        kasus_tanggal: List[str] = Form(None),
        current_user: dict = Depends(get_current_user),
        year: str = Form(""),
        half: str = Form(""),
    ):
        from xhtml2pdf import pisa

        def redirect(message, error=False):
            return _bab4_redirect(product_id, message, "error_msg" if error else "success_msg")

        product = _read_efek_product(supabase, product_id)
        if not product:
            return RedirectResponse(url="/", status_code=303)
        if not assert_same_tenant(current_user, product):
            _log_efek_action(log_activity, request, current_user, "generate", product, outcome="rejected")
            return redirect("Akses ditolak! Produk bukan milik perusahaan Anda.", error=True)

        period = _parse_efek_form_period(year, half)
        if not period:
            return redirect("Masukkan tahun empat digit dan pilih semester yang valid.", error=True)
        period_error = _generation_period_error(product, period, _current_efek_semester())
        if period_error:
            return redirect(period_error, error=True)

        year, half = period
        period_key = _format_efek_period(year, half)
        period_label = _efek_period_label(year, half)
        start_d, end_d = _efek_period_range(year, half)
        sign_d = _efek_signature_date(year, half)
        sign_label = _format_sign_date_id(sign_d)

        company = get_company_info(product.get("perusahaan"))

        has_cases = str(ada_kasus).strip().lower() in ("1", "true", "on", "yes")
        cases = (
            _collect_efek_kasus_rows(
                kasus_nama,
                kasus_jenis_kelamin,
                kasus_usia,
                kasus_jenis_efek,
                kasus_manifestasi,
                kasus_tanggal,
                format_date_id,
            )
            if has_cases
            else []
        )
        if has_cases and not cases:
            return redirect("Centang 'ada kasus' tapi detail kasus masih kosong.", error=True)

        html = templates.env.get_template("monitoring_efek_samping_block.html").render({
            "product": product,
            "company": company,
            "period_label": period_label,
            "period_start": format_date_id(start_d),
            "period_end": format_date_id(end_d),
            "cases": cases,
            "signature_place": "Bogor",
            "signature_date": sign_label,
            "apt_signature_uri": _apt_signature_uri(),
        })

        dest = io.BytesIO()
        pdf_status = pisa.CreatePDF(
            src=io.BytesIO(html.encode("UTF-8")),
            dest=dest,
            link_callback=pdf_link_callback,
        )
        if pdf_status.err:
            print(f"[EFEK SAMPING] pisa error: {pdf_status.err}")
            return redirect("Gagal merender PDF laporan efek samping.", error=True)
        new_pdf = dest.getvalue()

        existing_url = product.get(EFEK_PDF_URL)
        try:
            merged = await _merge_efek_pdfs((existing_url or "").strip(), new_pdf)
        except _EfekPdfError as exc:
            return redirect(str(exc), error=True)
        except Exception:
            logger.warning("Gagal menggabungkan PDF laporan efek samping")
            return redirect("Gagal menggabungkan PDF laporan.", error=True)

        try:
            path, file_url = upload_efek_samping_pdf(supabase, product["id"], merged)
        except Exception:
            logger.warning("Gagal mengunggah PDF laporan efek samping")
            return redirect("Gagal mengunggah PDF laporan ke storage.", error=True)

        try:
            updated = publish_efek_samping_pdf(
                supabase, product, {EFEK_PDF_URL: file_url, EFEK_PERIOD: period_key}, path
            )
        except Exception:
            return redirect("Status penyimpanan laporan belum terkonfirmasi. Periksa Bab 4 sebelum mencoba lagi.", error=True)
        if not updated:
            return redirect(EFEK_CONFLICT, error=True)

        _log_efek_action(
            log_activity, request, current_user, "generate", product,
            [
                _period_change(product, period_key),
                {"field": "URL laporan efek samping", "old": _audit_pdf_url(existing_url),
                 "new": _audit_pdf_url(file_url)},
            ],
        )
        return redirect(f"Laporan monitoring efek samping {period_label} berhasil dibuat.")

    @app.post("/products/{product_id}/monitoring-efek-samping/record-last-period")
    async def record_last_efek_period(
        request: Request,
        product_id: str,
        pdf_url: str = Form(""),
        year: str = Form(""),
        half: str = Form(""),
        current_user: dict = Depends(get_current_user),
    ):
        product = _read_efek_product(supabase, product_id)
        if not product:
            return _bab4_redirect(product_id, "Produk tidak ditemukan.", "error_msg")
        if not assert_same_tenant(current_user, product):
            _log_efek_action(log_activity, request, current_user, "update", product, outcome="rejected")
            return _bab4_redirect(product_id, "Akses ditolak! Produk bukan milik perusahaan Anda.", "error_msg")
        if not pdf_url.strip() or product.get(EFEK_PDF_URL) != pdf_url:
            return _bab4_redirect(product_id, EFEK_CONFLICT, "error_msg")

        period = _parse_efek_form_period(year, half)
        if not period or period > _current_efek_semester():
            return _bab4_redirect(
                product_id, "Pilih tahun dan semester hingga semester berjalan.", "error_msg"
            )
        period_key = _format_efek_period(*period)
        try:
            updated = conditional_efek_samping_update(supabase, product, {EFEK_PERIOD: period_key})
        except Exception:
            logger.warning("Gagal mencatat periode laporan efek samping")
            return _bab4_redirect(product_id, "Gagal menyimpan periode. Silakan coba lagi.", "error_msg")
        if not updated:
            return _bab4_redirect(product_id, EFEK_CONFLICT, "error_msg")

        _log_efek_action(
            log_activity, request, current_user, "update", product, [_period_change(product, period_key)]
        )
        return _bab4_redirect(
            product_id, f"Periode terakhir disimpan sebagai {_efek_period_label(*period)}."
        )

    @app.post("/products/{product_id}/monitoring-efek-samping/delete")
    async def delete_monitoring_efek_samping(
        request: Request,
        product_id: str,
        current_user: dict = Depends(get_current_user),
    ):
        return delete_efek_samping_report(
            request, product_id, current_user, supabase=supabase, log_activity=log_activity
        )
