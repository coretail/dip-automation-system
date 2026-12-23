"""E2E staging: upload PDF lewat UI -> pastikan sampai di R2 (bucket -stg).

HANYA untuk staging lokal. Menolak jalan bila base URL bukan localhost atau
.env.staging bukan DIP_APP_ENV=staging / R2_BUCKET_SUFFIX=-stg / STORAGE_BACKEND
dual|r2. TIDAK menyentuh prod. Tidak mencetak secret.
Kredensial (STAGING_BASE_URL, STAGING_ADMIN_EMAIL, STAGING_ADMIN_PASSWORD) ada di LOGIN.md di root repo (git-ignored): export jadi env var di shell yang menjalankan skrip ini, jangan di-hardcode di skrip.

Alur (halaman /admin/company-documents, butuh akun role admin staging):
  1. login lewat form /login
  2. klik "Upload/Ganti" baris NIB PT Erfi, pilih PDF uji bermarker unik, Simpan
  3. cek flash "berhasil diperbarui" di halaman
  4. baca balik objek dari R2 (legal-documents-stg) dan bandingkan byte-nya
  5. (opsional, --log) cek log staging: ada `storage_r2_ok ... path=<key>`
     dan TIDAK ada `storage_repair` baru sejak sebelum upload

Catatan: upload menimpa dokumen NIB PT Erfi di project Supabase STAGING
(bukan prod) dan objek `company-docs/nib_erfi.pdf` di bucket -stg. Key-nya
deterministik, jadi aman dijalankan berulang.

Prasyarat (sekali):
    pip install playwright boto3 python-dotenv
    playwright install chromium

Jalankan (staging harus hidup, mis. scripts/run_staging_8017.py dengan output
diarahkan ke file log):
    set STAGING_ADMIN_EMAIL=...        (PowerShell: $env:STAGING_ADMIN_EMAIL="...")
    set STAGING_ADMIN_PASSWORD=...
    py tests/e2e_upload_staging.py --log staging.log [--headed]

Exit code 0 = semua PASS, 1 = ada FAIL.
"""
from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
ENV_FILE = ROOT / ".env.staging"

DOC_TYPE = "nib"
COMPANY = "PT Erfi"
BUCKET_LOGICAL = "legal-documents"
KEY = "company-docs/nib_erfi.pdf"  # COMPANY_DOC_MAP["nib"] + slug "erfi"

RESULTS: list[tuple[str, bool, str]] = []


def record(name: str, ok: bool, detail: str = "") -> bool:
    RESULTS.append((name, bool(ok), detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" - {detail}" if detail else ""))
    return bool(ok)


def make_pdf(marker: str) -> bytes:
    """PDF 1 halaman minimal dengan teks marker (valid, ~400 byte)."""
    stream = f"BT /F1 12 Tf 72 720 Td ({marker}) Tj ET".encode()
    objs = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
        b"/Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for i, body in enumerate(objs, start=1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n".encode() + body + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objs) + 1}\n".encode() + b"0000000000 65535 f \n"
    for off in offsets:
        out += f"{off:010d} 00000 n \n".encode()
    out += (
        f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n"
    ).encode()
    return bytes(out)


def load_staging_env(base_url: str) -> dict:
    """Validate the CLI process before object_store lazily imports app.config."""
    from app.staging_preflight import (
        REQUIRED_KEYS, check_shell_clean, parse_dotenv_file,
        validate_effective_env, validate_staging_file,
    )

    if not ENV_FILE.exists():
        sys.exit(f"[ABORT] {ENV_FILE.name} tidak ditemukan.")
    try:
        check_shell_clean(os.environ, caller="upload-shell")
        cfg = parse_dotenv_file(ENV_FILE)
        validate_staging_file(cfg, caller="upload-file")
        guard(cfg, base_url)
        os.environ.update({key: cfg[key] for key in REQUIRED_KEYS})
        validate_effective_env(os.environ, caller="upload-effective")
    except RuntimeError as exc:
        sys.exit(f"[ABORT] {exc}")
    return cfg


def guard(cfg: dict, base_url: str) -> None:
    problems = []
    host = urlparse(base_url).hostname or ""
    if host not in ("127.0.0.1", "localhost"):
        problems.append(f"base URL '{base_url}' bukan localhost (staging lokal saja)")
    if cfg.get("DIP_APP_ENV", "").lower() != "staging":
        problems.append("DIP_APP_ENV != staging")
    if cfg.get("R2_BUCKET_SUFFIX", "") != "-stg":
        problems.append("R2_BUCKET_SUFFIX != -stg")
    if cfg.get("STORAGE_BACKEND", "").lower() not in ("dual", "r2"):
        problems.append("STORAGE_BACKEND bukan dual/r2")
    for k in ("R2_ACCOUNT_ID", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY"):
        if not cfg.get(k):
            problems.append(f"{k} kosong di .env.staging")
    if problems:
        sys.exit("[ABORT] guard gagal: " + "; ".join(problems))


def r2_client(cfg: dict):
    import boto3
    from botocore.config import Config

    return boto3.client(
        "s3",
        endpoint_url=f"https://{cfg['R2_ACCOUNT_ID']}.r2.cloudflarestorage.com",
        aws_access_key_id=cfg["R2_ACCESS_KEY_ID"],
        aws_secret_access_key=cfg["R2_SECRET_ACCESS_KEY"],
        region_name="auto",
        config=Config(signature_version="s3v4"),
    )


def run_ui(base_url: str, email: str, password: str, pdf_path: Path, headed: bool, mark_attempted) -> None:
    from playwright.sync_api import TimeoutError as PWTimeout
    from playwright.sync_api import sync_playwright

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=not headed)
        page = browser.new_context(base_url=base_url).new_page()
        page.set_default_timeout(20000)
        try:
            page.goto("/login")
            page.fill("input[name=email]", email)
            page.fill("input[name=password]", password)
            page.click("#login-submit-btn")
            try:
                page.wait_for_url(lambda u: "/login" not in u, timeout=30000)
                record("login admin staging", True)
            except PWTimeout:
                record("login admin staging", False, f"masih di {page.url}")
                return

            page.goto("/admin/company-documents")
            if "/admin/company-documents" not in page.url:
                record("akses halaman admin dokumen perusahaan", False,
                       f"redirect ke {page.url} (akun bukan admin?)")
                return
            btn = page.locator(
                f"button[onclick^='openUploadModal(\"{DOC_TYPE}\", \"{COMPANY}\"']"
            )
            record("tombol upload NIB PT Erfi ada", btn.count() == 1, f"count={btn.count()}")
            if btn.count() != 1:
                return
            btn.click()
            page.set_input_files("#modal-file-input", str(pdf_path))
            mark_attempted()
            page.click("#modal-submit-btn")
            page.wait_for_url("**/admin/company-documents")
            flash = page.get_by_text("berhasil diperbarui")
            try:
                flash.first.wait_for(state="visible", timeout=15000)
                record("flash 'berhasil diperbarui' tampil", True)
            except PWTimeout:
                err = page.get_by_text("Gagal upload")
                record("flash 'berhasil diperbarui' tampil", False,
                       "muncul 'Gagal upload'" if err.count() else "flash tidak muncul")
        finally:
            browser.close()


def restore_nib_if_owned(
    *, upload_attempted: bool, expected_row: dict, uploaded: bytes,
    prior: dict[str, bytes], read_row, read_objects, restore_object,
) -> tuple[str, list[str]]:
    """Restore only bytes still owned by this attempted fixture upload.

    Each object snapshot is (bytes, etag). Providers are read before mutation,
    then reread immediately before a conditional restore. The DB URL is never
    rewritten; its identity/value must still match the pre-test row.
    """
    def row_matches():
        row = read_row()
        return bool(row) and all(row.get(key) == expected_row.get(key)
                                 for key in ("id", "perusahaan", "file_url"))

    if not upload_attempted:
        try:
            snapshots = read_objects()
        except Exception:  # noqa: BLE001
            return "not_started_unverified", []
        if all(snapshots[p][0] == prior[p] for p in prior) and row_matches():
            return "not_started_unchanged", []
        return "not_started_changed_state", []

    if not row_matches():
        return "database_changed", []
    try:
        snapshots = read_objects()
    except Exception:  # noqa: BLE001
        return "ambiguous_read", []
    for provider, (body, etag) in snapshots.items():
        if body not in (prior[provider], uploaded):
            return f"foreign_object_{provider}", []
        if body == uploaded and not etag:
            return f"missing_etag_{provider}", []

    restored = []
    for provider, (body, etag) in snapshots.items():
        if body == prior[provider]:
            continue
        if not row_matches():
            return "database_changed_during_restore", restored
        try:
            current_body, current_etag = read_objects()[provider]
            if current_body != uploaded or current_etag != etag:
                return f"object_changed_during_restore_{provider}", restored
            if not restore_object(provider, prior[provider], etag):
                return f"conditional_restore_rejected_{provider}", restored
            restored.append(provider)
        except Exception:  # noqa: BLE001
            return f"conditional_restore_failed_{provider}", restored

    if not row_matches():
        return "database_changed_after_restore", restored
    try:
        final = read_objects()
    except Exception:  # noqa: BLE001
        return "ambiguous_final_read", restored
    if any(final[p][0] != prior[p] for p in prior):
        return "final_bytes_mismatch", restored
    return "restored", restored


def _supabase_object_snapshot(db) -> tuple[bytes, str | None]:
    bucket = db.storage.from_(BUCKET_LOGICAL)
    response = bucket._request("GET", ["object", BUCKET_LOGICAL, *KEY.split("/")])
    return response.content, response.headers.get("etag")


def _r2_object_snapshot(cfg: dict) -> tuple[bytes, str | None]:
    result = r2_client(cfg).get_object(
        Bucket=f"{BUCKET_LOGICAL}{cfg['R2_BUCKET_SUFFIX']}", Key=KEY
    )
    return result["Body"].read(), result.get("ETag")


def _conditional_restore_object(provider: str, db, cfg: dict, data: bytes, etag: str) -> bool:
    """Restore with the ETag observed on the exact uploaded test object."""
    if provider == "supabase":
        db.storage.from_(BUCKET_LOGICAL).update(KEY, data, {
            "content-type": "application/pdf",
            "upsert": True,
            "headers": {"If-Match": etag},
        })
        return True
    if provider == "r2":
        r2_client(cfg).put_object(
            Bucket=f"{BUCKET_LOGICAL}{cfg['R2_BUCKET_SUFFIX']}", Key=KEY,
            Body=data, ContentType="application/pdf", IfMatch=etag,
        )
        return True
    raise ValueError("unknown NIB storage provider")


def validate_nib_backend_url(file_url: str, canonical_url: str) -> tuple[bool, str]:
    """Refuse the fixed-key fixture unless the DB points at the active backend."""
    if not file_url:
        return False, "URL NIB DB kosong; upload fixture dibatalkan sebelum perubahan."
    if not canonical_url:
        return False, "URL kanonis backend aktif kosong; upload fixture dibatalkan sebelum perubahan."
    if file_url != canonical_url:
        return False, (
            "URL NIB DB tidak cocok dengan URL kanonis backend aktif; "
            "upload dibatalkan sebelum perubahan DB atau storage."
        )
    return True, "URL NIB cocok dengan backend aktif."


def preflight_nib_backend_url(file_url: str, db) -> tuple[bool, str]:
    """Build the canonical URL with the application storage helper, read-only."""
    from app import object_store

    canonical_url = object_store.public_url(BUCKET_LOGICAL, KEY, client=db)
    return validate_nib_backend_url(file_url, canonical_url)


def check_r2(cfg: dict, expected: bytes) -> None:
    from botocore.exceptions import ClientError

    bucket = f"{BUCKET_LOGICAL}{cfg['R2_BUCKET_SUFFIX']}"
    try:
        body = r2_client(cfg).get_object(Bucket=bucket, Key=KEY)["Body"].read()
    except ClientError as exc:
        record(f"objek ada di R2 {bucket}/{KEY}", False, str(exc.response.get("Error", {})))
        return
    record(f"objek ada di R2 {bucket}/{KEY}", True, f"{len(body)} byte")
    record("isi objek R2 identik dengan file yang diupload", body == expected)


def check_log(log_path: Path, start_offset: int) -> None:
    deadline = time.time() + 10
    text = ""
    ok_lines = []
    while time.time() < deadline:
        with open(log_path, "rb") as f:
            f.seek(start_offset)
            text = f.read().decode("utf-8", errors="replace")
        ok_lines = [l for l in text.splitlines() if "storage_r2_ok" in l and KEY in l]
        if ok_lines:
            break
        time.sleep(1)
    record("log staging: storage_r2_ok untuk key ini", len(ok_lines) >= 1,
           ok_lines[0].strip() if ok_lines else "baris tidak ditemukan")
    repair = [l for l in text.splitlines() if "storage_repair" in l and KEY in l]
    record("log staging: tidak ada storage_repair untuk key ini", bool(ok_lines) and not repair,
           repair[0].strip() if repair else "")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base-url", default=os.getenv("STAGING_BASE_URL", "http://127.0.0.1:8017"))
    ap.add_argument("--log", help="stdout log dari guarded scripts/run_staging_8017.py")
    ap.add_argument("--headed", action="store_true", help="tampilkan browser")
    args = ap.parse_args()

    email = os.getenv("STAGING_ADMIN_EMAIL", "")
    password = os.getenv("STAGING_ADMIN_PASSWORD", "")
    if not (email and password):
        sys.exit("[ABORT] set STAGING_ADMIN_EMAIL dan STAGING_ADMIN_PASSWORD (akun admin STAGING).")

    cfg = load_staging_env(args.base_url)

    log_path = Path(args.log) if args.log else None
    if not log_path:
        sys.exit("[ABORT] --log wajib agar capture storage dapat diverifikasi; E2E belum dimulai.")
    if not log_path.is_file():
        sys.exit("[ABORT] staging log tidak ditemukan; E2E belum dimulai.")
    initial_log = log_path.read_text(encoding="utf-8", errors="replace")
    if "STAGING PREFLIGHT PASS" not in initial_log:
        sys.exit("[ABORT] staging log tidak berisi marker preflight launcher; E2E belum dimulai.")

    # Preserve the existing NIB in both providers and its DB row. This script
    # intentionally uses the legacy fixed key, so every exit path restores it.
    from supabase import create_client
    db = create_client(cfg["SUPABASE_URL"], cfg["SUPABASE_SERVICE_ROLE_KEY"])
    row_resp = db.table("nib_documents").select("id,perusahaan,file_url").eq("perusahaan", COMPANY).limit(1).execute()
    prior_row = (row_resp.data or [None])[0]
    if prior_row is None or not prior_row.get("file_url"):
        sys.exit("[ABORT] NIB staging PT Erfi harus sudah ada agar fixture dapat dipulihkan.")
    url_matches, url_detail = preflight_nib_backend_url(prior_row.get("file_url"), db)
    if not url_matches:
        sys.exit(f"[ABORT] preflight URL NIB: {url_detail}")
    print(f"[PASS] preflight URL NIB: {url_detail}")
    prior_supabase, prior_supabase_etag = _supabase_object_snapshot(db)
    prior_r2, prior_r2_etag = _r2_object_snapshot(cfg)
    if not prior_supabase_etag or not prior_r2_etag:
        sys.exit("[ABORT] ETag backup NIB tidak tersedia; conditional restore tidak dapat dijamin.")

    import httpx

    try:
        r = httpx.get(args.base_url.rstrip("/") + "/health", timeout=5)
        record("staging hidup (/health)", r.status_code == 200, f"HTTP {r.status_code}")
    except Exception as exc:  # noqa: BLE001
        record("staging hidup (/health)", False, f"{type(exc).__name__}: {exc}")
        return 1

    marker = f"E2E-R2-{int(time.time())}"
    pdf = make_pdf(marker)
    pdf_path = ROOT / "_e2e_upload_tmp.pdf"
    pdf_path.write_bytes(pdf)

    start_offset = log_path.stat().st_size if log_path and log_path.exists() else 0
    attempted = {"value": False}
    try:
        try:
            run_ui(args.base_url, email, password, pdf_path, args.headed,
                   lambda: attempted.__setitem__("value", True))
        except Exception as exc:  # noqa: BLE001
            record("UI upload NIB staging selesai tanpa exception", False, type(exc).__name__)
        upload_attempted = attempted["value"]
        if upload_attempted:
            check_r2(cfg, pdf)
        else:
            record("UI upload NIB staging dimulai", False, "upload submit belum dimulai")
        if log_path and upload_attempted:
            check_log(log_path, start_offset)
        elif not log_path:
            print("[SKIP] cek log (tanpa --log)")
    finally:
        pdf_path.unlink(missing_ok=True)
        result, restored = restore_nib_if_owned(
            upload_attempted=upload_attempted,
            expected_row=prior_row,
            uploaded=pdf,
            prior={"supabase": prior_supabase, "r2": prior_r2},
            read_row=lambda: (db.table("nib_documents").select("id,perusahaan,file_url")
                              .eq("id", prior_row["id"]).limit(1).execute().data or [None])[0],
            read_objects=lambda: {
                "supabase": _supabase_object_snapshot(db),
                "r2": _r2_object_snapshot(cfg),
            },
            restore_object=lambda provider, data, etag: _conditional_restore_object(
                provider, db, cfg, data, etag
            ),
        )
        record("NIB backup restore state", result == "restored" if upload_attempted else result == "not_started_unchanged",
               f"state={result}; providers={','.join(restored) or 'none'}")
        final_row = (db.table("nib_documents").select("id,perusahaan,file_url")
                     .eq("id", prior_row["id"]).limit(1).execute().data or [None])[0]
        record("NIB database identity and URL retained",
               bool(final_row) and all(final_row.get(k) == prior_row.get(k)
                                       for k in ("id", "perusahaan", "file_url")))

    failed = [n for n, ok, _ in RESULTS if not ok]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} PASS")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
