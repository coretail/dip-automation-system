"""Unit & static checks for Bab III document mapping, checklist, template links, and finished-spec logo."""
from __future__ import annotations

import asyncio
import io
import logging
import os
import re
import sys
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ.setdefault("SUPABASE_URL", "https://ci.invalid.supabase.co")
os.environ.setdefault("SUPABASE_SERVICE_ROLE_KEY", "ci-dummy-service-role-key")
os.environ.setdefault("SUPABASE_KEY", "ci-dummy-anon-key")
os.environ.setdefault("STORAGE_BACKEND", "supabase")

from fastapi.templating import Jinja2Templates  # noqa: E402
from jinja2 import Environment, FileSystemLoader  # noqa: E402
from PIL import Image  # noqa: E402
from pypdf import PdfReader  # noqa: E402
from xhtml2pdf import pisa  # noqa: E402

from app.dip_documents import _bab3_attachment_sources  # noqa: E402
from app.pdf_assets import FINISHED_SPEC_LOGO_HEIGHT_PT, company_logo_image  # noqa: E402
from app.products_routes import register_products_routes  # noqa: E402


def _render_bab3_checklist(perusahaan: str, product: dict, finished_spec=None, company_sop=None) -> str:
    env = Environment(loader=FileSystemLoader(str(ROOT / "app" / "templates")))
    template = env.get_template("bab3_checklist.html")
    return template.render({
        "product": product,
        "perusahaan": perusahaan,
        "company": {"nama": perusahaan, "alamat": "Jl. Test", "email": "test@example.com"},
        "company_sop": company_sop or {},
        "processed_formula": [],
        "formula_total_percent": 0,
        "kop_image": None,
        "finished_spec": finished_spec,
    })


def _row_status(rendered_html: str, poin_no: str) -> str:
    pattern = rf"<tr><td>{re.escape(poin_no)}</td><td>.*?</td><td class=\"[^\"]+\">(.*?)</td></tr>"
    m = re.search(pattern, rendered_html, flags=re.DOTALL)
    assert m, f"Row for poin {poin_no} not found in bab3_checklist.html output"
    return m.group(1).strip()


def test_bab3_checklist_erfi_generator_only():
    html_out = _render_bab3_checklist(
        perusahaan="PT Erfi",
        product={"nama_produk": "Serum Erfi"},
        finished_spec={"id": "spec-1"},
    )
    assert _row_status(html_out, "5") == "Belum Ada"
    assert _row_status(html_out, "6a") == "Terlampir"


def test_bab3_checklist_erfi_upload_only():
    html_out = _render_bab3_checklist(
        perusahaan="PT Erfi",
        product={"nama_produk": "Serum Erfi", "spek_produk_jadi_file_url": "https://example.invalid/spj.pdf"},
        finished_spec=None,
    )
    assert _row_status(html_out, "5") == "Belum Ada"
    assert _row_status(html_out, "6a") == "Terlampir"


def test_bab3_checklist_erfi_analisa_produk_jadi():
    html_out = _render_bab3_checklist(
        perusahaan="PT Erfi",
        product={
            "nama_produk": "Serum Erfi",
            "analisa_produk_jadi_file_url": "https://example.invalid/coa.pdf",
        },
        finished_spec=None,
    )
    assert _row_status(html_out, "5") == "Terlampir"
    assert _row_status(html_out, "6a") == "Belum Ada"


def test_bab3_checklist_heka_unchanged():
    html_out = _render_bab3_checklist(
        perusahaan="PT Heka",
        product={
            "nama_produk": "Cream Heka",
            "spek_produk_jadi_file_url": "https://example.invalid/heka-spj.pdf",
        },
        finished_spec=None,
    )
    assert _row_status(html_out, "5") == "Terlampir"
    assert _row_status(html_out, "6a") == "Terlampir"


def test_bab3_attachment_sources_erfi_and_heka():
    product = {
        "cara_pembuatan_file_url": "u2",
        "sistem_penomoran_batch_file_url": "u4",
        "analisa_produk_jadi_file_url": "u5-analisa",
        "spek_produk_jadi_file_url": "u6a-upload",
        "spek_pengemas_file_url": "u6b",
        "laporan_uji_sig_file_url": "u7",
        "protokol_stabilitas_file_url": "u9",
        "hasil_stabilitas_file_url": "u10",
    }
    company_sop = {
        "protap_no_batch_url": "u3",
        "protap_pemeriksaan_fg_url": "u8",
    }

    # Erfi: upload SPJ takes precedence over generator bytes; poin 5 uses analisa column
    erfi_upload = _bab3_attachment_sources("PT Erfi", product, company_sop, finished_spec_pdf_bytes=b"%PDF-gen")
    assert erfi_upload == [
        "u2",
        "u3",
        "u4",
        "u5-analisa",
        "u6a-upload",
        "u6b",
        "u7",
        "u8",
        "u9",
        "u10",
    ]

    # Erfi: generator bytes used as fallback when upload SPJ is missing
    product_no_spj = {**product, "spek_produk_jadi_file_url": None}
    erfi_fallback = _bab3_attachment_sources("PT Erfi", product_no_spj, company_sop, finished_spec_pdf_bytes=b"%PDF-gen")
    assert erfi_fallback[3] == "u5-analisa"
    assert erfi_fallback[4] == b"%PDF-gen"

    # Heka: poin 5 uses spek_produk_jadi_file_url, poin 6a is always None
    heka = _bab3_attachment_sources("PT Heka", product, company_sop, finished_spec_pdf_bytes=b"%PDF-gen")
    assert heka[3] == "u6a-upload"
    assert heka[4] is None


def test_static_template_and_dip_documents_invariants():
    edit_html = (ROOT / "app" / "templates" / "edit_product.html").read_text(encoding="utf-8")
    assert "'6b. Spesifikasi Bahan Pengemas' if product.perusahaan == 'PT Erfi' else '6. Spesifikasi Bahan Pengemas'" in edit_html

    erfi_start = edit_html.index("{% if product.perusahaan == 'PT Erfi' %}")
    erfi_else = edit_html.index("{% else %}", erfi_start)
    erfi_end = edit_html.index("{% endif %}", erfi_else)
    erfi_block = edit_html[erfi_start:erfi_else]
    heka_block = edit_html[erfi_else:erfi_end]
    analisa_card = "pdf_upload_card('5. Analisa Produk Jadi', 'analisa_produk_jadi_file', product.analisa_produk_jadi_file_url)"
    assert analisa_card in erfi_block
    assert erfi_block.index(analisa_card) < erfi_block.index("6a. Spesifikasi Produk Jadi")
    assert "analisa_produk_jadi_file" not in heka_block

    audit_src = (ROOT / "migration" / "audit_storage.py").read_text(encoding="utf-8")
    backfill_src = (ROOT / "migration" / "backfill_r2_urls.py").read_text(encoding="utf-8")
    col_entry = '("products", "analisa_produk_jadi_file_url")'
    assert col_entry in audit_src
    assert col_entry in backfill_src

    sql_016 = (ROOT / "migration" / "016_add_analisa_produk_jadi_file_url.sql").read_text(encoding="utf-8")
    assert "ADD COLUMN IF NOT EXISTS analisa_produk_jadi_file_url text" in sql_016
    assert "NOTIFY pgrst, 'reload schema';" in sql_016

    form_html = (ROOT / "app" / "templates" / "finished_spec_form.html").read_text(encoding="utf-8")
    assert 'href="/products/{{ product.id }}/edit"' not in form_html
    assert form_html.count('href="/products/{{ product.id }}/edit?tab=bab3"') >= 2

    dip_docs_src = (ROOT / "app" / "dip_documents.py").read_text(encoding="utf-8")
    assert '"product_batches"' not in dip_docs_src
    assert '"latest_batch"' not in dip_docs_src

    main_src = (ROOT / "app" / "main.py").read_text(encoding="utf-8")
    assert "import tempfile" not in main_src
    assert "NamedTemporaryFile" not in main_src


def test_company_logo_image_erfi_heka_and_edge_cases():
    static_images = (ROOT / "app" / "static" / "images").resolve()
    for fname in ("logo_erfi.png", "logo_heka.png"):
        uri = f"/static/images/{fname}"
        info = company_logo_image({"logo": uri})
        assert info is not None, f"Expected logo info for {uri}"
        src_path = Path(info["src"]).resolve()
        assert src_path.is_absolute() and src_path.is_file()
        assert src_path.parent == static_images
        with Image.open(src_path) as img:
            px_w, px_h = img.size
        assert info["height"] == round(FINISHED_SPEC_LOGO_HEIGHT_PT, 1)
        assert info["width"] == round(FINISHED_SPEC_LOGO_HEIGHT_PT * px_w / px_h, 1)

    assert company_logo_image(None) is None
    assert company_logo_image({}) is None
    assert company_logo_image({"logo": "https://evil.example/logo.png"}) is None
    assert company_logo_image({"logo": "/static/images/tidak_ada.png"}) is None


def test_finished_spec_pdf_embeds_logo_image_without_resource_policy_block():
    company = {
        "nama": "PT. ERFI KARYA ABADI",
        "logo": "/static/images/logo_erfi.png",
        "alamat": "Jl. Kampung Klapanunggal, Bogor",
        "email": "info@erfi.example",
        "website": "erfi.example",
    }
    logo_image = company_logo_image(company)
    assert logo_image is not None

    env = Environment(loader=FileSystemLoader(str(ROOT / "app" / "templates")))
    template = env.get_template("finished_spec_pdf.html")
    html_out = template.render({
        "product": {"nama_produk": "Serum Uji Logo"},
        "spec": {
            "kode_produk": "ERF-001",
            "kota_persetujuan": "Bogor",
            "disetujui_oleh": "QC Manager",
            "sections": [
                {
                    "title": "Pemerian",
                    "rows": [{"parameter": "Bentuk", "spesifikasi": "Cairan", "metode": "Visual", "rowspan": 1}],
                }
            ],
        },
        "company": company,
        "logo_image": logo_image,
        "tanggal_disetujui_formatted": "3 Desember 2026",
    })

    assert "Nomor: PM/EKA/FL/017/03" in html_out
    assert "017/02" not in html_out

    records: list[str] = []

    class _CaptureHandler(logging.Handler):
        def emit(self, record):
            records.append(self.format(record))

    xh_logger = logging.getLogger("xhtml2pdf")
    handler = _CaptureHandler()
    xh_logger.addHandler(handler)
    try:
        out_io = io.BytesIO()
        pdf = pisa.CreatePDF(io.BytesIO(html_out.encode("UTF-8")), dest=out_io, encoding="UTF-8")
    finally:
        xh_logger.removeHandler(handler)

    assert not pdf.err, f"xhtml2pdf error: {pdf.err}"
    assert not any("resource policy" in msg.lower() for msg in records), f"Blocked by resource policy: {records}"

    reader = PdfReader(io.BytesIO(out_io.getvalue()))
    assert len(reader.pages) >= 1
    assert len(reader.pages[0].images) >= 1, "Page 1 of finished_spec_pdf must embed at least 1 logo image XObject"


def _run_download_finished_spec(shared_erfi, sections):
    class _FakeQuery:
        def __init__(self, table_name):
            self.table_name = table_name

        def select(self, *a, **k):
            return self

        def eq(self, *a, **k):
            return self

        def single(self):
            return self

        def execute(self):
            if self.table_name == "products":
                return SimpleNamespace(data={"nama_produk": "Serum Uji", "perusahaan": "PT Erfi"})
            if self.table_name == "product_finished_specs":
                return SimpleNamespace(data=[{
                    "kode_produk": "K1",
                    "tanggal_disetujui": None,
                    "kota_persetujuan": "Bogor",
                    "disetujui_oleh": "QC",
                    "sections": sections,
                }])
            return SimpleNamespace(data=[])

    class _FakeSupabase:
        def table(self, name):
            return _FakeQuery(name)

    class _FakeApp:
        def __init__(self):
            self.routes = {}

        def _reg(self, method, path):
            def dec(fn):
                self.routes[(method, path)] = fn
                return fn
            return dec

        def get(self, path, **k):
            return self._reg("GET", path)

        def post(self, path, **k):
            return self._reg("POST", path)

    fake_app = _FakeApp()
    tpl = Jinja2Templates(directory=str(ROOT / "app" / "templates"))
    register_products_routes(
        fake_app,
        get_current_user=lambda: {"id": "u1", "role": "admin", "perusahaan": "PT Erfi"},
        supabase=_FakeSupabase(),
        templates=tpl,
        log_activity=lambda *a, **k: None,
        compute_status_na=lambda *a, **k: {},
        get_company_info=lambda _p: shared_erfi,
        format_date_id=lambda _d: "-",
        get_ed_notification_count=lambda *a, **k: 0,
        COMPANY_INFO={"PT Erfi": shared_erfi},
        slugify=lambda v: "serum-uji",
        _resolve_variant_components=lambda *a, **k: [],
        _flag_bahan_aktif=lambda *a, **k: False,
        _build_diff_changes=lambda *a, **k: [],
        _logo_render_width=lambda *a, **k: 100,
        _pdf_link_callback=lambda uri, rel: uri,
    )
    fn = fake_app.routes[("GET", "/products/{product_id}/finished-spec/download")]
    resp = asyncio.run(fn("prod-1", {"id": "u1", "role": "admin", "perusahaan": "PT Erfi"}))
    assert resp.status_code == 200
    return resp


def _erfi_company():
    return {
        "nama": "PT. ERFI KARYA ABADI",
        "logo": "/static/images/logo_erfi.png",
        "alamat": "Jl. Test",
        "email": "a@b.c",
        "website": "erfi.example",
    }


def _response_pdf_text(resp) -> str:
    if getattr(resp, "body", None) is not None:
        raw_bytes = resp.body
    else:
        async def _read():
            chunks = []
            async for chunk in resp.body_iterator:
                chunks.append(chunk if isinstance(chunk, bytes) else chunk.encode("utf-8"))
            return b"".join(chunks)

        raw_bytes = asyncio.run(_read())

    reader = PdfReader(io.BytesIO(raw_bytes))
    return "\n".join(page.extract_text() or "" for page in reader.pages)


def test_download_finished_spec_does_not_mutate_shared_company_info():
    shared_erfi = _erfi_company()
    _run_download_finished_spec(shared_erfi, [])
    assert "logo_width" not in shared_erfi


def _pengemasan_sekunder_rows(pisah: bool):
    flag = {"pisah_metode": True} if pisah else {}
    return [{
        "title": "Pengemasan Sekunder",
        "rows": [
            {"parameter": "No NA", "spesifikasi": "NA123", "metode": "Visual"},
            {"parameter": "Masa Kadaluarsa", "spesifikasi": "2 tahun", "metode": "Visual"},
            {"parameter": "Kesesuaian Jenis Kemasan (Innerbox)", "spesifikasi": "", "metode": "Visual", **flag},
            {"parameter": "Penandaan pada Kemasan (Innerbox)", "spesifikasi": "Tercantum jelas", "metode": "Visual", **flag},
        ],
    }]


def test_finished_spec_pisah_metode_flag_splits_merged_metode_cells():
    # Tanpa flag: perilaku lama dipertahankan, 4 baris "Visual" berurutan -> 1 sel gabungan.
    text_merged = _response_pdf_text(_run_download_finished_spec(_erfi_company(), _pengemasan_sekunder_rows(False)))
    assert text_merged.count("Visual") == 1, text_merged
    # Dengan flag pada 2 baris terakhir: No NA + Masa Kadaluarsa tetap 1 sel, lalu masing-masing 1 sel.
    text_split = _response_pdf_text(_run_download_finished_spec(_erfi_company(), _pengemasan_sekunder_rows(True)))
    assert text_split.count("Visual") == 3, text_split




def test_finished_spec_content_disposition_uses_spaces():
    resp = _run_download_finished_spec(_erfi_company(), [])
    cd = resp.headers.get("Content-Disposition") or ""
    assert cd.startswith('attachment; filename="Spesifikasi Produk Jadi Serum Uji.pdf"; filename*=UTF-8\'\'')
    assert "Spesifikasi%20Produk%20Jadi%20Serum%20Uji.pdf" in cd


def test_qualquan_xlsx_content_disposition_uses_spaces():
    class _FakeQuery:
        def __init__(self, table_name):
            self.table_name = table_name

        def select(self, *a, **k):
            return self

        def eq(self, *a, **k):
            return self

        def order(self, *a, **k):
            return self

        def limit(self, *a, **k):
            return self

        def single(self):
            return self

        def execute(self):
            if self.table_name == "products":
                return SimpleNamespace(data=[{"id": "prod-1", "nama_produk": "Serum Uji", "perusahaan": "PT Erfi", "brands": {"name": "Erfi", "producers": {"name": "PT Erfi"}}}])
            return SimpleNamespace(data=[])

    class _FakeSupabase:
        def table(self, name):
            return _FakeQuery(name)

    class _FakeApp:
        def __init__(self):
            self.routes = {}

        def _reg(self, method, path):
            def dec(fn):
                self.routes[(method, path)] = fn
                return fn
            return dec

        def get(self, path, **k):
            return self._reg("GET", path)

        def post(self, path, **k):
            return self._reg("POST", path)

    fake_app = _FakeApp()
    tpl = Jinja2Templates(directory=str(ROOT / "app" / "templates"))
    shared_erfi = _erfi_company()
    register_products_routes(
        fake_app,
        get_current_user=lambda: {"id": "u1", "role": "admin", "perusahaan": "PT Erfi"},
        supabase=_FakeSupabase(),
        templates=tpl,
        log_activity=lambda *a, **k: None,
        compute_status_na=lambda *a, **k: {},
        get_company_info=lambda _p: shared_erfi,
        format_date_id=lambda _d: "-",
        get_ed_notification_count=lambda *a, **k: 0,
        COMPANY_INFO={"PT Erfi": shared_erfi},
        slugify=lambda v: "serum-uji",
        _resolve_variant_components=lambda *a, **k: [],
        _flag_bahan_aktif=lambda *a, **k: False,
        _build_diff_changes=lambda *a, **k: [],
        _logo_render_width=lambda *a, **k: 100,
        _pdf_link_callback=lambda uri, rel: uri,
    )
    fn = fake_app.routes[("GET", "/products/{product_id}/qualitative-quantitative/export-xlsx")]
    req = SimpleNamespace(url=SimpleNamespace(path="/products/prod-1/qualitative-quantitative/export-xlsx"), headers={})
    resp = asyncio.run(fn(req, "prod-1", {"id": "u1", "role": "admin", "perusahaan": "PT Erfi"}))
    cd = resp.headers.get("Content-Disposition") or ""
    assert cd == 'attachment; filename="Qual Quan Formula Serum Uji.xlsx"; filename*=UTF-8\'\'Qual%20Quan%20Formula%20Serum%20Uji.xlsx', cd


def test_dip_documents_content_disposition_and_zip_naming():
    import zipfile
    from app.dip_documents import register_dip_document_routes

    class _FakeQuery:
        def __init__(self, table_name):
            self.table_name = table_name

        def select(self, *a, **k):
            return self

        def eq(self, *a, **k):
            return self

        def in_(self, *a, **k):
            return self

        def neq(self, *a, **k):
            return self

        def is_(self, *a, **k):
            return self

        def order(self, *a, **k):
            return self

        def limit(self, *a, **k):
            return self

        def single(self):
            return self

        def execute(self):
            if self.table_name == "products":
                return SimpleNamespace(data={
                    "id": "prod-1",
                    "nama_produk": "Serum Uji",
                    "perusahaan": "PT Erfi",
                    "brands": {"name": "Erfi", "producers": {"name": "PT Erfi"}},
                })
            if self.table_name == "product_formula_lines":
                return SimpleNamespace(data=[{
                    "raw_material_id": "rm-1",
                    "variant_id": None,
                    "persentase": 100,
                    "raw_materials": {
                        "id": "rm-1",
                        "nama_dagang": "Aqua / Air",
                        "perusahaan": "PT Erfi",
                        "journal_link": "https://example.com/jurnal",
                        "raw_material_components": [],
                        "raw_material_composition_variants": [],
                    },
                }])
            if self.table_name == "raw_material_batches":
                return SimpleNamespace(data=[{
                    "id": "b-1",
                    "raw_material_id": "rm-1",
                    "no_batch": "B001",
                    "perusahaan": "PT Erfi",
                }])
            if self.table_name == "company_sops":
                return SimpleNamespace(data=[])
            return SimpleNamespace(data=[])

    class _FakeSupabase:
        def table(self, name):
            return _FakeQuery(name)

    class _FakeApp:
        def __init__(self):
            self.routes = {}

        def _reg(self, method, path):
            def dec(fn):
                self.routes[(method, path)] = fn
                return fn
            return dec

        def get(self, path, **k):
            return self._reg("GET", path)

        def post(self, path, **k):
            return self._reg("POST", path)

    fake_app = _FakeApp()
    tpl = Jinja2Templates(directory=str(ROOT / "app" / "templates"))
    shared_erfi = _erfi_company()
    register_dip_document_routes(
        fake_app,
        get_current_user=lambda: {"id": "u1", "role": "admin", "perusahaan": "PT Erfi"},
        templates=tpl,
        supabase=_FakeSupabase(),
        get_company_info=lambda _p: shared_erfi,
        format_date_id=lambda _d: "-",
        _apply_company_specific_docs=lambda rm, _p: rm,
        _resolve_variant_components=lambda *a, **k: [],
        _pdf_link_callback=lambda uri, rel: uri,
        _logo_render_width=lambda *a, **k: 100,
    )
    user = {"id": "u1", "role": "admin", "perusahaan": "PT Erfi"}

    r_bab1 = asyncio.run(fake_app.routes[("GET", "/products/{product_id}/bab1/download")]("prod-1", user))
    assert r_bab1.headers["Content-Disposition"] == (
        'attachment; filename="BAB I Dok Administrasi Serum Uji.pdf"; '
        "filename*=UTF-8''BAB%20I%20Dok%20Administrasi%20Serum%20Uji.pdf"
    )

    r_bab2 = asyncio.run(fake_app.routes[("GET", "/products/{product_id}/bab2/download")]("prod-1", user))
    assert r_bab2.headers["Content-Disposition"] == (
        'attachment; filename="BAB II Data Mutu Bahan Baku Serum Uji.pdf"; '
        "filename*=UTF-8''BAB%20II%20Data%20Mutu%20Bahan%20Baku%20Serum%20Uji.pdf"
    )

    r_bab3 = asyncio.run(fake_app.routes[("GET", "/products/{product_id}/bab3/download")]("prod-1", user))
    assert r_bab3.headers["Content-Disposition"] == (
        'attachment; filename="BAB III Data Mutu Kosmetik Serum Uji.pdf"; '
        "filename*=UTF-8''BAB%20III%20Data%20Mutu%20Kosmetik%20Serum%20Uji.pdf"
    )
    r_bab3_prev = asyncio.run(fake_app.routes[("GET", "/products/{product_id}/bab3/preview")]("prod-1", user))
    assert r_bab3_prev.headers["Content-Disposition"].startswith("inline; filename=")
    assert "filename*=UTF-8''BAB%20III%20Data%20Mutu%20Kosmetik%20Serum%20Uji.pdf" in r_bab3_prev.headers["Content-Disposition"]

    r_bab4 = asyncio.run(fake_app.routes[("GET", "/products/{product_id}/bab4/download")]("prod-1", user))
    assert r_bab4.headers["Content-Disposition"] == (
        'attachment; filename="BAB IV Data Keamanan Serum Uji.pdf"; '
        "filename*=UTF-8''BAB%20IV%20Data%20Keamanan%20Serum%20Uji.pdf"
    )
    r_bab4_prev = asyncio.run(fake_app.routes[("GET", "/products/{product_id}/bab4/preview")]("prod-1", user))
    assert r_bab4_prev.headers["Content-Disposition"].startswith("inline; filename=")
    assert "filename*=UTF-8''BAB%20IV%20Data%20Keamanan%20Serum%20Uji.pdf" in r_bab4_prev.headers["Content-Disposition"]

    r_zip = asyncio.run(fake_app.routes[("GET", "/products/{product_id}/bab2/download-zip")]("prod-1", user))
    assert r_zip.headers["Content-Disposition"] == (
        'attachment; filename="BAB II Data Mutu Bahan Baku Serum Uji.zip"; '
        "filename*=UTF-8''BAB%20II%20Data%20Mutu%20Bahan%20Baku%20Serum%20Uji.zip"
    )

    async def _collect_body(resp):
        if getattr(resp, "body", None) is not None:
            return resp.body
        chunks = []
        async for chunk in resp.body_iterator:
            chunks.append(chunk)
        return b"".join(chunks)

    zip_bytes = asyncio.run(_collect_body(r_zip))
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
        names = set(zf.namelist())
    root = "BAB II Data Mutu Bahan Baku Serum Uji"
    assert f"{root}/00 Checklist Bab II.pdf" in names, names
    assert f"{root}/01 Aqua Air/1 Spesifikasi Bahan Baku.pdf" in names, names
    assert f"{root}/01 Aqua Air/2 Catatan Pemeriksaan Bahan Baku.pdf" in names, names
    assert f"{root}/Daftar Jurnal.txt" in names, names


def test_bab2_zip_parallel_fetch_stored_and_fallback():
    import zipfile
    import app.dip_documents as dip_docs

    class _FakeQuery:
        def __init__(self, table_name):
            self.table_name = table_name
            self.filters = {}

        def select(self, *a, **k):
            return self

        def eq(self, col, val, *a, **k):
            self.filters[col] = val
            return self

        def in_(self, *a, **k):
            return self

        def neq(self, *a, **k):
            return self

        def is_(self, *a, **k):
            return self

        def order(self, *a, **k):
            return self

        def limit(self, *a, **k):
            return self

        def single(self):
            return self

        def execute(self):
            if self.table_name == "products":
                return SimpleNamespace(data={
                    "id": "prod-zip",
                    "nama_produk": "Serum Uji",
                    "perusahaan": "PT Erfi",
                    "brands": {"name": "Erfi", "producers": {"name": "PT Erfi"}},
                })
            if self.table_name == "cpkb_raw_material":
                return SimpleNamespace(data=[{"file_url": "https://fake.r2.dev/sop-erfi.pdf"}])
            if self.table_name == "product_formula_lines":
                return SimpleNamespace(data=[
                    {
                        "raw_material_id": "rm-1",
                        "variant_id": None,
                        "persentase": 80,
                        "raw_materials": {
                            "id": "rm-1",
                            "nama_dagang": "Aqua / Air",
                            "perusahaan": "PT Erfi",
                            "spec_sheet_file_url": "https://fake.r2.dev/rm1-spec.pdf",
                            "msds_file_url": "https://fake.r2.dev/rm1-msds.pdf",
                            "journal_link": "https://example.com/jurnal-1",
                            "raw_material_components": [],
                            "raw_material_composition_variants": [],
                        },
                    },
                    {
                        "raw_material_id": "rm-2",
                        "variant_id": None,
                        "persentase": 20,
                        "raw_materials": {
                            "id": "rm-2",
                            "nama_dagang": "Glycerin",
                            "perusahaan": "PT Erfi",
                            "spec_sheet_file_url": None,
                            "msds_file_url": None,
                            "journal_link": None,
                            "raw_material_components": [],
                            "raw_material_composition_variants": [],
                        },
                    },
                ])
            if self.table_name == "raw_material_batches":
                all_batches = [
                    {
                        "id": "b-1",
                        "raw_material_id": "rm-1",
                        "no_batch": "B001",
                        "perusahaan": "PT Erfi",
                        "qc_report_file_url": "https://fake.r2.dev/rm1-qc.pdf",
                        "coa_file_url": "https://fake.r2.dev/rm1-coa.pdf",
                        "halal_batch_file_url": "https://fake.r2.dev/rm1-halal.pdf",
                    },
                    {
                        "id": "b-2",
                        "raw_material_id": "rm-2",
                        "no_batch": "B002",
                        "perusahaan": "PT Erfi",
                        "qc_report_file_url": None,
                        "coa_file_url": "https://fake.r2.dev/rm2-coa.pdf",
                        "halal_batch_file_url": None,
                    },
                ]
                rm_id = self.filters.get("raw_material_id")
                if rm_id is not None:
                    return SimpleNamespace(data=[b for b in all_batches if b["raw_material_id"] == rm_id])
                return SimpleNamespace(data=all_batches)
            return SimpleNamespace(data=[])

    class _FakeSupabase:
        def table(self, name):
            return _FakeQuery(name)

    class _FakeApp:
        def __init__(self):
            self.routes = {}

        def _reg(self, method, path):
            def dec(fn):
                self.routes[(method, path)] = fn
                return fn
            return dec

        def get(self, path, **k):
            return self._reg("GET", path)

        def post(self, path, **k):
            return self._reg("POST", path)

    fake_app = _FakeApp()
    tpl = Jinja2Templates(directory=str(ROOT / "app" / "templates"))
    shared_erfi = _erfi_company()
    dip_docs.register_dip_document_routes(
        fake_app,
        get_current_user=lambda: {"id": "u1", "role": "admin", "perusahaan": "PT Erfi"},
        templates=tpl,
        supabase=_FakeSupabase(),
        get_company_info=lambda _p: shared_erfi,
        format_date_id=lambda _d: "-",
        _apply_company_specific_docs=lambda rm, _p: rm,
        _resolve_variant_components=lambda *a, **k: [],
        _pdf_link_callback=lambda uri, rel: uri,
        _logo_render_width=lambda *a, **k: 100,
    )

    in_flight = 0
    max_in_flight = 0
    orig_fetch = dip_docs.fetch_storage_bytes

    async def _fake_fetch(_client, url, label="", timeout=30):
        nonlocal in_flight, max_in_flight
        in_flight += 1
        max_in_flight = max(max_in_flight, in_flight)
        try:
            await asyncio.sleep(0.01)
            return f"%PDF-1.4 {label} ({url})".encode("utf-8")
        finally:
            in_flight -= 1

    dip_docs.fetch_storage_bytes = _fake_fetch
    try:
        user = {"id": "u1", "role": "admin", "perusahaan": "PT Erfi"}
        r_zip = asyncio.run(fake_app.routes[("GET", "/products/{product_id}/bab2/download-zip")]("prod-zip", user))
    finally:
        dip_docs.fetch_storage_bytes = orig_fetch

    assert max_in_flight > 1, f"Expected concurrent fetches, got max_in_flight={max_in_flight}"
    assert getattr(r_zip, "body", None) is not None

    with zipfile.ZipFile(io.BytesIO(r_zip.body)) as zf:
        root = "BAB II Data Mutu Bahan Baku Serum Uji"
        expected_names = [
            f"{root}/00 Checklist Bab II.pdf",
            f"{root}/00 SOP CPKB PT Erfi.pdf",
            f"{root}/01 Aqua Air/1 Spesifikasi Bahan Baku.pdf",
            f"{root}/01 Aqua Air/2 Catatan Pemeriksaan Bahan Baku.pdf",
            f"{root}/01 Aqua Air/3 CoA.pdf",
            f"{root}/01 Aqua Air/4 Sertifikat Halal.pdf",
            f"{root}/01 Aqua Air/5 MSDS.pdf",
            f"{root}/02 Glycerin/1 Spesifikasi Bahan Baku.pdf",
            f"{root}/02 Glycerin/2 Catatan Pemeriksaan Bahan Baku.pdf",
            f"{root}/02 Glycerin/3 CoA.pdf",
            f"{root}/02 Glycerin/PERHATIAN.txt",
            f"{root}/Daftar Jurnal.txt",
        ]
        assert zf.namelist() == expected_names, zf.namelist()
        assert all(info.compress_type == zipfile.ZIP_STORED for info in zf.infolist()), [
            (info.filename, info.compress_type) for info in zf.infolist()
        ]
        assert zf.read(f"{root}/01 Aqua Air/1 Spesifikasi Bahan Baku.pdf").startswith(b"%PDF-1.4 PDF Spesifikasi Asli")
        assert zf.read(f"{root}/02 Glycerin/1 Spesifikasi Bahan Baku.pdf").startswith(b"%PDF")
        assert zf.read(f"{root}/02 Glycerin/2 Catatan Pemeriksaan Bahan Baku.pdf").startswith(b"%PDF")
        perhatian = zf.read(f"{root}/02 Glycerin/PERHATIAN.txt").decode("utf-8")
        assert "Sertifikat Halal" in perhatian and "MSDS" in perhatian and "CoA" not in perhatian


def main() -> int:
    tests = [(n, f) for n, f in sorted(globals().items()) if n.startswith("test_") and callable(f)]
    failures = []
    for name, func in tests:
        try:
            func()
            print(f"[PASS] {name}")
        except Exception as exc:  # noqa: BLE001
            failures.append(f"{name}: {type(exc).__name__}: {exc}")
            print(f"[FAIL] {name}: {type(exc).__name__}: {exc}")
    if failures:
        return 1
    print(f"PASS {len(tests)} bab3 document tests")
    return 0


if __name__ == "__main__":
    sys.exit(main())
