"""Public Link BPOM - permalink untuk verifikator BPOM.

Route /dip/[slug-nama-produk]-[id] bersifat PUBLIK (tanpa login) & permanen
(tidak ada masa expired) supaya bisa dilampirkan ke portal e-registration BPOM
dan tetap hidup bertahun-tahun.
Contoh: /dip/sunscreen-serum-spf-50-e623d2e4-1234-5678-9abc-def012345678

Keamanan akses file:
  - PDF gabungan tiap Bab (I, II, III, IV) -> di-stream lewat backend
    (proxy), browser tidak pernah menyentuh storage langsung.
  - File individu di Supabase Storage (CoA, Halal, MSDS, Spesifikasi)
    -> short-lived signed URL (default 1 jam) yang di-generate otomatis
    tiap kali halaman hub dibuka.

Modul ini adalah refactor murni dari blok "PUBLIC LINK BPOM" yang sebelumnya
berada di app/main.py. Tidak ada perubahan perilaku: URL, response, status
code, pesan error, dan urutan pemanggilan tetap sama.

Semua dependency dari main.py di-inject sebagai parameter supaya tidak ada
circular import (pola yang sama seperti notes_routes, efek_samping,
raw_materials_routes, dan po_routes).
"""

import hmac
import re
import uuid
from datetime import datetime
from zoneinfo import ZoneInfo

from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import HTMLResponse

from app import object_store
from app.journal_link import safe_journal_href
from app.zip_utils import build_content_disposition
from app.offload import offload_blocking

# Zona waktu bisnis (WIB) — harus nilainya sama dengan main.py
WIB = ZoneInfo("Asia/Jakarta")


# Batas rate-limit portal publik /dip/* (F-08). Satu nama, satu tempat, mudah diubah.
# Dua lapis (rerata per slowapi: shared_limit(scope) agar hitungan total lintas route):
#   Lapis 1 per-IP (utama, key _client_ip): bab 20/minute, ZIP 5/minute.
#   Lapis 2 per-produk (batas atas lintas IP, key product_id): 120/minute.
# Hub tetap per-IP 60/minute. Alasan: 1 kunjungan = 1 hub + ≤9 klik; ZIP paling berat.
DIP_HUB_LIMIT = "60/minute"
DIP_BAB_LIMIT = "20/minute"
DIP_ZIP_LIMIT = "5/minute"
DIP_PRODUCT_LIMIT = "120/minute"


def _dip_product_key(extract_id_from_slug, client_ip):
    """key_func per-PRODUK (lapis 2): product_id SAJA, tanpa token/query.

    Fallback slug/ID tidak valid: IP klien (bukan bucket global); tidak
    pernah melempar exception.
    """
    def _key(request: Request) -> str:
        try:
            slug_id = str(request.path_params.get("slug_id") or "")
            product_id = extract_id_from_slug(slug_id)
            pid = str(product_id or "")
            try:
                uuid_obj = uuid.UUID(pid)
                return f"dip-product:{str(uuid_obj).lower()}"
            except ValueError:
                pass
        except Exception:
            pass
        try:
            return f"dip-ip:{client_ip(request)}"
        except Exception:
            return "dip-ip:-"

    return _key


def bab2_journal_link(rm: dict) -> str | None:
    """Link jurnal (URL EKSTERNAL, bukan storage) bahan baku untuk hub publik.

    Dinormalisasi lewat ``app.journal_link.safe_journal_href`` (tanpa raise;
    nilai kosong/tidak valid -> None) sehingga aman dipakai langsung sebagai
    href di template. Sengaja TIDAK lewat ``_storage_signed_url``: itu khusus
    URL objek storage (Supabase/R2), sedangkan journal_link adalah URL jurnal
    eksternal yang dibuka apa adanya di tab baru.
    """
    return safe_journal_href((rm or {}).get("journal_link"))


def bab2_material_entry(rm: dict, files: list, journal: str | None) -> dict | None:
    """Satu entri bahan baku untuk daftar Bab II hub publik.

    Bahan tetap tampil kalau punya file storage ATAU link jurnal
    (``files or journal``). Kunci ``"files"`` tetap HANYA berisi file storage
    (jurnal tidak ikut dihitung, template menampilkan ``m.files|length``),
    sedangkan link jurnal dibawa di kunci terpisah ``"journal_link"``.
    """
    if not files and not journal:
        return None
    return {
        "nama": rm.get("nama_dagang") or "Unknown",
        "kode": rm.get("kode_bahan_baku") or "-",
        "files": files,
        "journal_link": journal,
    }


def register_dip_public_routes(
    app: FastAPI,
    templates,
    supabase,
    get_company_info,
    extract_id_from_slug,
    client_ip,
    apply_company_specific_docs,
    parse_storage_url,
    bab_generators,
    download_bab2_zip,
    limiter,
    log_activity=None,
):
    """Daftarkan seluruh route publik /dip/* ke aplikasi.

    Parameter:
      app                       : instance FastAPI
      templates                 : Jinja2Templates
      supabase                  : klien Supabase
      get_company_info          : pemetaan perusahaan -> data kop surat
      extract_id_from_slug      : ambil UUID produk dari slug publik
      client_ip                 : helper IPAddr request
      apply_company_specific_docs : timpa spec/msds bahan baku per perusahaan
      parse_storage_url         : (url) -> (bucket, path) dari public storage URL
      bab_generators            : dict {"1".."4"} pemetaan bab -> fungsi generator
      download_bab2_zip         : generator ZIP Bab II
    """

    def _storage_signed_url(public_url: str, expires_in: int = 3600):
        """Generate short-lived signed URL dari public URL Supabase Storage.
        Fail-closed: kalau parsing/generate gagal, kembalikan None agar URL storage
        asli tidak bocor ke halaman publik."""
        if not public_url:
            return None
        bucket, path = parse_storage_url(public_url)
        if not bucket or not path:
            return None
        try:
            signed = object_store.signed_url(bucket, path, expires_in, client=supabase)
            return signed
        except Exception as e:
            print(f"Gagal generate signed URL ({bucket}/{path}): {e}")
            return None

    def _audit_public_access(product_id: str, bab: str, request: Request):
        """Catat akses publik yang BERHASIL via log_activity (entity_id UUID produk).

        Aktor sentinel "public" (tanpa profil palsu). Token / query ?access=
        tidak pernah ditulis ke payload log. Kegagalan log (fail-open di
        log_activity) tidak boleh membuat request publik gagal.
        """
        if log_activity is None:
            return
        try:
            actor = {"id": None, "full_name": "public"}
            label = "Akses publik DIP Bab %s" % bab if bab else "Akses publik hub DIP"
            log_activity(
                actor, "public_access", "product", product_id, label,
                changes=[{"field": "bab", "note": bab or "hub"}],
                request=request, source="public",
            )
        except Exception:
            pass

    def _get_audit_username(request: Request) -> str:
        """Best-effort ambil username (full_name) user yang sedang login, buat log audit
        public link. Kalau tidak login / token invalid / query gagal, return '-' supaya
        log tetap jalan. Dipanggil di route publik yang TIDAK boleh gagal gara-gara ini."""
        token_cookie = request.cookies.get("access_token")
        if not token_cookie:
            return "-"
        try:
            token = token_cookie.replace("Bearer ", "")
            user_auth = supabase.auth.get_user(token)
            user_data = user_auth.user
            if not user_data:
                return "-"
            profile_res = supabase.table("profiles").select("full_name").eq("id", user_data.id).execute()
            if profile_res.data and profile_res.data[0].get("full_name"):
                return profile_res.data[0]["full_name"]
            return user_data.email or "-"
        except Exception:
            return "-"

    def _audit_public_link(product_id: str, product_name: str, ip_address: str, user_agent: str, username: str = "-"):
        """Catat setiap akses ke public link DIP (/dip/[slug]-[id]).
        Field DB: product_id, visited_at (timestamp), ip_address, user_agent.
        1) Simpan ke tabel khusus public_link_audits (sudah dibuat di Supabase).
        2) Fallback ke activity_logs kalau tabel khusus belum dibuat, biar tidak ada akses yang hilang.
        Kegagalan logging TIDAK pernah mengganggu halaman (diamankan try/except)."""
        # 1. Cetak ke terminal supaya terpantau realtime (produk ditampilkan sebagai NAMA, bukan id)
        now_str = datetime.now(WIB).strftime("%Y-%m-%d %H:%M:%S WIB")
        print("\n" + "=" * 60)
        print(f"🔗 [PUBLIC LINK OPENED] | {now_str}")
        print(f"   • Product   : {product_name or product_id}")
        print(f"   • IP        : {ip_address}")
        print(f"   • User-Agent: {(user_agent or '-')[:120]}")
        print(f"   • Username  : {username or '-'}")
        print("=" * 60)

        # 2. Simpan ke tabel audit khusus (public_link_audits)
        try:
            supabase.table("public_link_audits").insert({
                "product_id": product_id,
                "visited_at": datetime.now(ZoneInfo("UTC")).isoformat(),
                "ip_address": ip_address,
                "user_agent": (user_agent or "-")[:500],
            }).execute()
            return
        except Exception as e:
            print(f"[AUDIT PUBLIC LINK] Gagal simpan ke public_link_audits: {e}")

        # 3. Fallback: simpan ke activity_logs (tabel lama) biar akses tetap tercatat
        try:
            supabase.table("activity_logs").insert({
                "actor_id": None,
                "actor_name": "System",
                "action": "public_link_visit",
                "entity_type": "product",
                "entity_id": product_id,
                "entity_label": product_name or "Public link DIP dibuka",
                "changes": [
                    {"field": "ip_address", "note": ip_address},
                    {"field": "user_agent", "note": (user_agent or "-")[:500]},
                    {"field": "username", "note": username or "-"},
                ],
            }).execute()
        except Exception as e:
            print(f"[AUDIT PUBLIC LINK] Gagal simpan ke activity_logs: {e}")

    # Shared limit instances (slowapi: scope bernama agar hitungan total lintas
    # route, bukan per-endpoint): per-IP dan per-produk.
    _bab_ip = limiter.shared_limit(DIP_BAB_LIMIT, scope="dip-bab-ip", key_func=client_ip)
    _zip_ip = limiter.shared_limit(DIP_ZIP_LIMIT, scope="dip-zip-ip", key_func=client_ip)
    _hub_ip = limiter.shared_limit(DIP_HUB_LIMIT, scope="dip-hub-ip", key_func=client_ip)
    _product = limiter.shared_limit(
        DIP_PRODUCT_LIMIT, scope="dip-product",
        key_func=_dip_product_key(extract_id_from_slug, client_ip),
    )

    @app.get("/dip/{slug_id}", response_class=HTMLResponse)
    @_hub_ip
    @offload_blocking
    def dip_public_hub(request: Request, slug_id: str, access: str = None):
        """Landing page/hub publik khusus verifikator BPOM untuk 1 produk.

        Format URL: /dip/[slug-nama-produk]-[id]
        Contoh: /dip/sunscreen-serum-spf-50-e623d2e4-...
        """
        product_id = extract_id_from_slug(slug_id)
        provided_token = access or request.query_params.get("access")
        if not _dip_public_check_product(product_id, provided_token):
            raise HTTPException(status_code=404, detail="Dokumen tidak ditemukan.")

        try:
            prod_resp = supabase.table("products") \
                .select("*, brands(name, producers(name))") \
                .eq("id", product_id) \
                .eq("is_deleted", False) \
                .single() \
                .execute()
            product = prod_resp.data if prod_resp.data else None
        except Exception as e:
            print(f"[PUBLIC HUB] Produk {product_id} tidak ditemukan: {e}")
            product = None
        if not product:
            raise HTTPException(status_code=404, detail="Dokumen tidak ditemukan.")

        # Audit log: catat setiap kali public link dibuka (product_id, timestamp, IP, user-agent, username)
        _audit_public_link(
            product_id=product_id,
            product_name=product.get("nama_produk") or "Produk",
            ip_address=client_ip(request),
            user_agent=request.headers.get("user-agent") or "-",
            username=_get_audit_username(request),
        )
        _audit_public_access(product_id, "", request)

        perusahaan = product.get("perusahaan") or "PT Erfi"
        company = get_company_info(perusahaan)

        # Normalisasi relasi brand (supabase bisa return dict atau list tergantung setup)
        brand_info = product.get("brands") or {}
        if isinstance(brand_info, list):
            brand_info = brand_info[0] if brand_info else {}
        producers = brand_info.get("producers") or {}
        if isinstance(producers, list):
            producers = producers[0] if producers else {}
        brand_name = brand_info.get("name")
        producer_name = producers.get("name")

        # --- Kumpulin daftar file Bab II per bahan baku (Spesifikasi, CoA, Halal, MSDS) ---
        bab2_materials = []
        try:
            lines_resp = supabase.table("product_formula_lines") \
                .select("raw_material_id, raw_materials(*)") \
                .eq("product_id", product_id) \
                .execute()

            seen_ids = set()
            raw_materials = []
            for line in (lines_resp.data or []):
                rm = line.get("raw_materials")
                if isinstance(rm, list) and rm:
                    rm = rm[0]
                if isinstance(rm, dict) and rm.get("id") and rm["id"] not in seen_ids:
                    seen_ids.add(rm["id"])
                    raw_materials.append(rm)

            for rm in raw_materials:
                # Timpa spec/msds dengan data company-specific (biar gak tertukar antar-PT)
                apply_company_specific_docs(rm, perusahaan)

                batch = None
                try:
                    batch_resp = supabase.table("raw_material_batches") \
                        .select("*") \
                        .eq("raw_material_id", rm["id"]) \
                        .eq("perusahaan", perusahaan) \
                        .neq("kesimpulan", "lab") \
                        .order("created_at", desc=True) \
                        .limit(1) \
                        .execute()
                    batch = batch_resp.data[0] if batch_resp.data else None
                except Exception as e:
                    print(f"[PUBLIC HUB] Gagal ambil batch bahan baku: {e}")

                candidate_files = [
                    {"label": "Spesifikasi Bahan Baku", "url": rm.get("spec_sheet_file_url"), "icon": "fa-file-lines"},
                    {"label": "Catatan Pemeriksaan Bahan Baku", "url": batch.get("qc_report_file_url") if batch else None, "icon": "fa-clipboard-check"},
                    {"label": "CoA (Certificate of Analysis)", "url": batch.get("coa_file_url") if batch else None, "icon": "fa-file-circle-check"},
                    {"label": "Sertifikat Halal", "url": batch.get("halal_batch_file_url") if batch else None, "icon": "fa-file-shield"},
                    {"label": "MSDS (Material Safety Data Sheet)", "url": rm.get("msds_file_url"), "icon": "fa-file-circle-exclamation"},
                ]
                files = []
                for f in candidate_files:
                    if f["url"]:
                        signed_url = _storage_signed_url(f["url"])
                        if not signed_url:
                            continue
                        files.append({
                            "label": f["label"],
                            "icon": f["icon"],
                            "url": signed_url
                        })
                # Link jurnal = URL eksternal (jangan lewat _storage_signed_url).
                journal = bab2_journal_link(rm)
                # Bahan tampil bila punya file storage ATAU link jurnal.
                entry = bab2_material_entry(rm, files, journal)
                if entry:
                    bab2_materials.append(entry)
        except Exception as e:
            print(f"[PUBLIC HUB] Gagal kumpulin file Bab II: {e}")

        return templates.TemplateResponse(
            request=request,
            name="dip_public_hub.html",
            context={
                "product": product,
                # Produk yang sudah terdaftar BPOM tetap memakai URL legacy tanpa
                # token; produk lain perlu membawa capability token ke tautannya.
                "public_access_token": product.get("public_access_token") if not product.get("bpom_registered_link") else None,
                "company": company,
                "perusahaan": perusahaan,
                "brand_name": brand_name,
                "producer_name": producer_name,
                "bab2_materials": bab2_materials,
                "tanggal_generate": datetime.now(WIB).strftime("%d %B %Y %H:%M WIB"),
            }
        )

    def _tokens_equal(a: str | None, b: str | None) -> bool:
        """Perbandingan timing-safe untuk token publik.

        Bytes dipakai agar token non-ASCII tidak melempar TypeError
        (bila terjadi, exception di jalur ini berarti akses ditolak).
        """
        if not a or not b:
            return False
        return hmac.compare_digest(str(a).encode("utf-8"), str(b).encode("utf-8"))

    def _dip_public_check_product(product_id: str, provided_token: str = None) -> bool:
        """Validasi produk untuk akses publik /dip/.

        UUID tetap dipakai sebagai identifier/routing. Capability token (jika ada)
        menjadi lapisan otorisasi terpisah. Produk lama tanpa token tetap diizinkan
        (legacy mode), termasuk produk yang sudah terdaftar di BPOM.

        Aturan revoke (SATU definisi, dipakai di satu tempat ini): produk dianggap
        DICABUT bila `public_access_enabled is False` ATAU
        `public_access_revoked_at` tidak null. Cek revoke terjadi SEBELUM cabang
        "bpom_registered_link tanpa token", jadi produk BPOM yang dicabut tetap
        404.
        """
        try:
            check = supabase.table("products").select(
                "id, is_deleted, public_access_enabled, public_access_token, bpom_registered_link, public_access_revoked_at"
            ).eq("id", product_id).single().execute()
            product = check.data if check.data else None
            if not product or product.get("is_deleted"):
                return False
            if product.get("public_access_enabled") is False:
                return False
            if product.get("public_access_revoked_at") is not None:
                return False
            token = product.get("public_access_token")
            registered = bool(product.get("bpom_registered_link"))
            if token:
                if _tokens_equal(provided_token, token):
                    return True
                # Produk terdaftar BPOM: izinkan akses legacy tanpa token agar
                # link yang sudah masuk registrasi tetap berfungsi.
                if registered and not provided_token:
                    return True
                return False
            return True
        except Exception as e:
            # Fail-closed: bila query capability gagal (kolom belum ada di DB
            # migrasi 007, error transient Supabase, dsb.), TOLAK akses — jangan
            # jatuh ke mode legacy tanpa cek token, karena itu membuat produk
            # apa pun bisa diakses publik hanya dengan UUID-nya.
            print(f"\n[PUBLIC DIP] Gagal memeriksa produk publik (fail-closed, akses ditolak): {type(e).__name__}")
            return False

    async def _dip_stream_bab(product_id: str, bab_num: str, as_attachment: bool, provided_token: str = None, request=None):
        """Stream PDF gabungan Bab I-IV lewat backend (proxy), tanpa login."""
        if not _dip_public_check_product(product_id, provided_token):
            raise HTTPException(status_code=404, detail="Dokumen tidak ditemukan.")
        gen = bab_generators.get(bab_num)
        if not gen:
            raise HTTPException(status_code=404, detail="Bab tidak ditemukan.")
        try:
            resp = await gen(product_id, None)
        except HTTPException:
            raise
        except Exception as e:
            import traceback
            print(f"\n🔴 [PUBLIC DIP ERROR] Gagal generate Bab {bab_num} untuk product_id={product_id}")
            print(f"   Error: {e}")
            traceback.print_exc()
            raise HTTPException(status_code=500, detail="Dokumen sedang tidak dapat diproses. Silakan coba beberapa saat lagi.")
        disposition = "attachment" if as_attachment else "inline"
        current = resp.headers.get("Content-Disposition") or build_content_disposition("document.pdf", disposition)
        if re.match(r"^\s*(attachment|inline)\b", current, flags=re.IGNORECASE):
            resp.headers["Content-Disposition"] = re.sub(
                r"^\s*(attachment|inline)\b", disposition, current, count=1, flags=re.IGNORECASE
            )
        else:
            resp.headers["Content-Disposition"] = f"{disposition}; {current}"
        if request is not None:
            _audit_public_access(product_id, bab_num, request)
        return resp

    @app.get("/dip/{slug_id}/bab1")
    @_bab_ip
    @_product
    async def dip_public_bab1(slug_id: str, request: Request, access: str = None):
        product_id = extract_id_from_slug(slug_id)
        provided_token = access or request.query_params.get("access")
        if not _dip_public_check_product(product_id, provided_token):
            raise HTTPException(status_code=404, detail="Dokumen tidak ditemukan.")
        return await _dip_stream_bab(product_id, "1", False, provided_token, request=request)

    @app.get("/dip/{slug_id}/bab1/download")
    @_bab_ip
    @_product
    async def dip_public_bab1_download(slug_id: str, request: Request, access: str = None):
        product_id = extract_id_from_slug(slug_id)
        provided_token = access or request.query_params.get("access")
        if not _dip_public_check_product(product_id, provided_token):
            raise HTTPException(status_code=404, detail="Dokumen tidak ditemukan.")
        return await _dip_stream_bab(product_id, "1", True, provided_token, request=request)

    @app.get("/dip/{slug_id}/bab2")
    @_bab_ip
    @_product
    async def dip_public_bab2(slug_id: str, request: Request, access: str = None):
        product_id = extract_id_from_slug(slug_id)
        provided_token = access or request.query_params.get("access")
        if not _dip_public_check_product(product_id, provided_token):
            raise HTTPException(status_code=404, detail="Dokumen tidak ditemukan.")
        return await _dip_stream_bab(product_id, "2", False, provided_token, request=request)

    @app.get("/dip/{slug_id}/bab2/download")
    @_bab_ip
    @_product
    async def dip_public_bab2_download(slug_id: str, request: Request, access: str = None):
        product_id = extract_id_from_slug(slug_id)
        provided_token = access or request.query_params.get("access")
        if not _dip_public_check_product(product_id, provided_token):
            raise HTTPException(status_code=404, detail="Dokumen tidak ditemukan.")
        return await _dip_stream_bab(product_id, "2", True, provided_token, request=request)

    @app.get("/dip/{slug_id}/bab3")
    @_bab_ip
    @_product
    async def dip_public_bab3(slug_id: str, request: Request, access: str = None):
        product_id = extract_id_from_slug(slug_id)
        provided_token = access or request.query_params.get("access")
        if not _dip_public_check_product(product_id, provided_token):
            raise HTTPException(status_code=404, detail="Dokumen tidak ditemukan.")
        return await _dip_stream_bab(product_id, "3", False, provided_token, request=request)

    @app.get("/dip/{slug_id}/bab3/download")
    @_bab_ip
    @_product
    async def dip_public_bab3_download(slug_id: str, request: Request, access: str = None):
        product_id = extract_id_from_slug(slug_id)
        provided_token = access or request.query_params.get("access")
        if not _dip_public_check_product(product_id, provided_token):
            raise HTTPException(status_code=404, detail="Dokumen tidak ditemukan.")
        return await _dip_stream_bab(product_id, "3", True, provided_token, request=request)

    @app.get("/dip/{slug_id}/bab4")
    @_bab_ip
    @_product
    async def dip_public_bab4(slug_id: str, request: Request, access: str = None):
        product_id = extract_id_from_slug(slug_id)
        provided_token = access or request.query_params.get("access")
        if not _dip_public_check_product(product_id, provided_token):
            raise HTTPException(status_code=404, detail="Dokumen tidak ditemukan.")
        return await _dip_stream_bab(product_id, "4", False, provided_token, request=request)

    @app.get("/dip/{slug_id}/bab4/download")
    @_bab_ip
    @_product
    async def dip_public_bab4_download(slug_id: str, request: Request, access: str = None):
        product_id = extract_id_from_slug(slug_id)
        provided_token = access or request.query_params.get("access")
        if not _dip_public_check_product(product_id, provided_token):
            raise HTTPException(status_code=404, detail="Dokumen tidak ditemukan.")
        return await _dip_stream_bab(product_id, "4", True, provided_token, request=request)

    @app.get("/dip/{slug_id}/bab2/zip")
    @_zip_ip
    @_product
    async def dip_public_bab2_zip(slug_id: str, request: Request, access: str = None):
        """Stream ZIP Bab II (folder per bahan baku) lewat backend, tanpa login."""
        product_id = extract_id_from_slug(slug_id)
        provided_token = access or request.query_params.get("access")
        if not _dip_public_check_product(product_id, provided_token):
            raise HTTPException(status_code=404, detail="Dokumen tidak ditemukan.")
        try:
            _result = await download_bab2_zip(product_id, None)
            _audit_public_access(product_id, "2-zip", request)
            return _result
        except HTTPException:
            raise
        except Exception as e:
            import traceback
            print(f"\n🔴 [PUBLIC DIP ZIP ERROR] Gagal generate ZIP Bab 2 untuk product_id={product_id}")
            print(f"   Error: {e}")
            traceback.print_exc()
            raise HTTPException(status_code=500, detail="Dokumen sedang tidak dapat diproses. Silakan coba beberapa saat lagi.")
