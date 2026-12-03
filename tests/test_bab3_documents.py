"""Unit & static checks for Bab III document mapping, checklist, and template links."""
from __future__ import annotations

import os
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ.setdefault("SUPABASE_URL", "https://ci.invalid.supabase.co")
os.environ.setdefault("SUPABASE_SERVICE_ROLE_KEY", "ci-dummy-service-role-key")
os.environ.setdefault("SUPABASE_KEY", "ci-dummy-anon-key")
os.environ.setdefault("STORAGE_BACKEND", "supabase")

from jinja2 import Environment, FileSystemLoader  # noqa: E402

from app.dip_documents import _bab3_attachment_sources  # noqa: E402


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

    form_html = (ROOT / "app" / "templates" / "finished_spec_form.html").read_text(encoding="utf-8")
    assert 'href="/products/{{ product.id }}/edit"' not in form_html
    assert form_html.count('href="/products/{{ product.id }}/edit?tab=bab3"') >= 2

    dip_docs_src = (ROOT / "app" / "dip_documents.py").read_text(encoding="utf-8")
    assert '"product_batches"' not in dip_docs_src
    assert '"latest_batch"' not in dip_docs_src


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
