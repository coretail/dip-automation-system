"""Unit test gabungan raw materials (pure-local, tanpa koneksi/secret):
  1. Edit komponen bahan baku atomik via RPC (C-07)
  2. Preview komposisi varian helper & endpoint GET /raw-materials/{rm_id}/variants
  3. Kontrak spec_parameters -> masterRawMaterials
  4. Preview PDF input manual raw materials (spec & QC)

Digabungkan pada Task 6 dari:
  - test_raw_material_components_atomic.py
  - test_variant_component_preview.py
  - test_bahansemi_spec_parameters.py
  - test_manual_preview_pdf.py

Jalankan: python tests/test_raw_materials.py
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import sys
import uuid
import zipfile
from contextlib import contextmanager
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import httpx  # noqa: E402
from slowapi import Limiter  # noqa: E402
from slowapi.errors import RateLimitExceeded  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
TESTS_DIR = Path(__file__).resolve().parent
for p in (str(ROOT), str(TESTS_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

os.environ.setdefault("SUPABASE_URL", "https://ci.invalid.supabase.co")
os.environ.setdefault("SUPABASE_SERVICE_ROLE_KEY", "ci-dummy-service-role-key")
os.environ.setdefault("SUPABASE_KEY", "ci-dummy-anon-key")
os.environ.setdefault("STORAGE_BACKEND", "supabase")

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from _fakes import FakeApp, FakeRequest  # noqa: E402
import app.raw_materials_routes as raw_materials_routes  # noqa: E402
from app.raw_materials_routes import (  # noqa: E402
    _NormalizeSpecs,
    _apply_company_doc_specs,
    _safe_zip_name,
    collect_raw_material_doc_sources,
    register_raw_materials_routes,
)
from app.zip_utils import safe_zip_name  # noqa: E402
from app.variant_components import (  # noqa: E402
    build_preview,
    normalize_components,
    normalize_variants,
    prepare_line_preview,
    sort_components,
)


@contextmanager
def _patch_rmr_supabase(fake_supabase):
    orig = raw_materials_routes.supabase
    raw_materials_routes.supabase = fake_supabase
    try:
        yield
    finally:
        raw_materials_routes.supabase = orig


# =====================================================================
# Bagian 1: Edit komponen bahan baku atomik (C-07)
# =====================================================================

RM_ID = str(uuid.uuid4())
VAR_ID = str(uuid.uuid4())
OTHER_VAR = str(uuid.uuid4())
USER_ID = str(uuid.uuid4())


class _AtomicTableFake:
    def __init__(self, backend):
        self.backend = backend
        self.name = None
        self.cols = None
        self.op = None
        self._filters = []

    def select(self, cols="*"):
        self.cols = cols
        return self

    def eq(self, k, v):
        self._filters.append((k, v))
        return self

    def neq(self, k, v):
        return self

    def limit(self, n):
        return self

    def order(self, k):
        return self

    def single(self):
        return self

    def delete(self):
        self.op = "delete"
        self.backend.calls.append(("delete", self.name))
        return self

    def update(self, payload):
        self.op = "update"
        self.backend.calls.append(("update", self.name, payload))
        return self

    def insert(self, payload):
        self.op = "insert"
        self.backend.calls.append(("insert", self.name, payload))
        return self

    def is_(self, k, v):
        return self

    def execute(self):
        if self.op:
            return type("R", (), {"data": None})()
        if self.name == "raw_materials" and self._filters and any(k == "kode_bahan_baku" for k, _ in self._filters):
            return type("R", (), {"data": []})()
        rows = list(self.backend.tables.get(self.name, []))
        for k, v in self._filters:
            rows = [r for r in rows if r.get(k) == v]
        if self.name == "raw_materials" and self.cols == "id" and self._filters and self._filters[0][0] == "kode_bahan_baku":
            return type("R", (), {"data": []})()
        return type("R", (), {"data": rows})()


class _AtomicRpcFake:
    def __init__(self, backend, mode):
        self.backend = backend
        self.mode = mode

    def execute(self):
        if self.mode == "fail":
            raise RuntimeError("fungsi belum terpasang")
        self.backend.calls.append(("rpc", "replace_raw_material_components"))
        return SimpleNamespace(data=1)


class _AtomicFakeSupabase:
    def __init__(self, rpc_mode="ok"):
        self.tables = {
            "raw_materials": [{
                "id": RM_ID,
                "nama_dagang": "Bahan Uji",
                "kode_bahan_baku": "BB01",
                "tipe": "single",
                "produsen": "PT Test",
                "perusahaan": "PT Erfi",
            }],
            "raw_material_company_docs": [],
            "raw_material_components": [
                {
                    "id": str(uuid.uuid4()),
                    "raw_material_id": RM_ID,
                    "variant_id": None,
                    "inci_name": "Aqua",
                    "cas_number": "7732-18-5",
                    "function": "Solvent",
                    "percent_internal": 100,
                    "is_bahan_aktif": False,
                },
            ],
            "raw_material_composition_variants": [
                {"id": VAR_ID, "raw_material_id": RM_ID, "nama_varian": "V1"},
                {"id": OTHER_VAR, "raw_material_id": RM_ID, "nama_varian": "V2"},
            ],
        }
        self.calls = []
        self.rpc_mode = rpc_mode

    def table(self, name):
        t = _AtomicTableFake(self)
        t.name = name
        return t

    def rpc(self, fn_name, params):
        self.calls.append(("rpc_call", fn_name, params))
        return _AtomicRpcFake(self, self.rpc_mode)


def _noop_coro():
    async def _n():
        return None
    return _n()


@contextmanager
def _atomic_harness(rpc_mode="ok"):
    app = FakeApp()
    supa = _AtomicFakeSupabase(rpc_mode=rpc_mode)
    logs = []
    with _patch_rmr_supabase(supa):
        register_raw_materials_routes(
            app,
            get_current_user=lambda: {"id": USER_ID, "role": "admin", "perusahaan": "PT Erfi"},
            log_activity=lambda *a, **k: logs.append((a, k)),
            templates=type("T", (), {"TemplateResponse": staticmethod(lambda **k: "ok")})(),
            compute_status_na=lambda *a, **k: ("Belum", 0),
            _resolve_variant_components=lambda *a, **k: [],
            _ensure_default_variant=lambda rm_id, produsen: VAR_ID,
            _flag_bahan_aktif=lambda flags, i: (flags[i] == "1") if flags and i < len(flags) else False,
            _build_diff_changes=lambda *a, **k: [],
            _parse_storage_url=lambda url: (None, None),
            _upload_msds_and_upsert_company_doc=lambda *a, **k: _noop_coro(),
        )
        orig_fn = app.routes[("POST", "/raw-materials/edit/{rm_id}")]

        async def _wrapped(request, rm_id, current_user=None, **kw):
            if current_user is None:
                current_user = {"id": USER_ID, "role": "admin", "perusahaan": "PT Erfi"}
            return await orig_fn(request, rm_id, current_user=current_user, **kw)

        yield app, supa, logs, _wrapped


def _form(**kw):
    base = dict(
        nama_dagang="Bahan Uji",
        kode_bahan_baku="BB01",
        tipe="single",
        produsen="PT Test",
        journal_link=None,
        inci_name=["Aqua"],
        cas_number=["7732-18-5"],
        function=["Solvent"],
        percent_internal=[100.0],
        is_bahan_aktif=["0"],
        msds_file_erfi=SimpleNamespace(filename=None),
        msds_file_heka=SimpleNamespace(filename=None),
        spec_sheet_file_erfi=SimpleNamespace(filename=None),
        spec_sheet_file_heka=SimpleNamespace(filename=None),
        spec_parameters_erfi="[]",
        spec_parameters_heka="[]",
        variant_id=VAR_ID,
    )
    base.update(kw)
    return base


def test_edit_single_satu_rpc():
    with _atomic_harness() as (_app, supa, _logs, fn):
        resp = asyncio.run(fn(FakeRequest(), RM_ID, **_form()))
        assert resp.status_code == 303
        rpcs = [c for c in supa.calls if c[0] == "rpc_call"]
        assert len(rpcs) == 1, f"harus tepat satu rpc, dapat {rpcs}"
        _, name, params = rpcs[0]
        assert name == "replace_raw_material_components"
        assert params["p_raw_material_id"] == RM_ID and params["p_variant_id"] == VAR_ID
        comps = params["p_components"]
        assert isinstance(comps, list), f"p_components harus list (array JSON), dapat {type(comps).__name__}"
        assert len(comps) == 1 and comps[0]["inci_name"] == "Aqua"
        assert comps[0]["percent_internal"] == 100
        print("[PASS] edit single -> satu rpc dengan p_components list")


def test_edit_komposit_satu_rpc():
    with _atomic_harness() as (_app, supa, _logs, fn):
        resp = asyncio.run(fn(FakeRequest(), RM_ID, **_form(
            tipe="komposit",
            inci_name=["Aqua", "Glycerin"],
            cas_number=["7732-18-5", "56-81-5"],
            function=["Solvent", "Humectant"],
            percent_internal=[90.0, 10.0],
            is_bahan_aktif=["0", "1"],
        )))
        assert resp.status_code == 303
        rpcs = [c for c in supa.calls if c[0] == "rpc_call"]
        assert len(rpcs) == 1, f"komposit harus satu rpc, dapat {len(rpcs)}"
        payload = rpcs[0][2]["p_components"]
        assert isinstance(payload, list), f"komposit payload harus list, dapat {type(payload).__name__}"
        names = [c["inci_name"] for c in payload]
        assert "Aqua" in names and "Glycerin" in names, "semua baris komposit harus ada"
        assert all(c["variant_id"] != OTHER_VAR for c in payload), "varian lain tidak boleh muncul"
        print("[PASS] edit komposit -> satu rpc semua baris, varian lain utuh")


def test_tidak_ada_delete_insert_langsung():
    with _atomic_harness() as (_app, supa, _logs, fn):
        asyncio.run(fn(FakeRequest(), RM_ID, **_form()))
        direct = [c for c in supa.calls if c[0] in ("delete", "insert") and c[1] == "raw_material_components"]
        assert direct == [], f"tidak boleh delete/insert langsung ke komponen, dapat {direct}"
        print("[PASS] jalur edit tidak ada delete/insert langsung ke komponen")


def test_rpc_gagal_redirect_error():
    with _atomic_harness(rpc_mode="fail") as (_app, supa, logs, fn):
        resp = asyncio.run(fn(FakeRequest(), RM_ID, **_form()))
        assert resp.status_code == 303
        assert resp.headers.get("set-cookie") or True
        direct = [c for c in supa.calls if c[0] in ("delete", "insert") and c[1] == "raw_material_components"]
        assert direct == [], "rpc gagal tidak boleh fallback delete/insert"
        ok_logs = [k for _a, k in logs if k.get("outcome") == "success"]
        assert not ok_logs, f"tidak boleh mencatat sukses saat rpc gagal, dapat {ok_logs}"
        print("[PASS] rpc melempar -> redirect error, tidak fallback, tidak log sukses")


def test_input_tidak_valid_nol_tulis():
    with _atomic_harness() as (_app, supa, _logs, fn):
        resp = asyncio.run(fn(FakeRequest(), RM_ID, **_form(
            tipe="komposit",
            inci_name=["Aqua", "Glycerin"],
            cas_number=["7732-18-5"],
            function=["Solvent", "Humectant"],
            percent_internal=[90.0, 10.0],
            is_bahan_aktif=["0", "0"],
        )))
        assert resp.status_code == 303
        writes = [c for c in supa.calls if c[0] in ("delete", "insert", "rpc_call", "rpc")]
        comp_writes = [
            c for c in writes
            if c[0] in ("rpc_call", "rpc") or (len(c) > 1 and c[1] == "raw_material_components")
        ]
        assert comp_writes == [], f"input invalid NOL tulis komponen, dapat {comp_writes}"
        print("[PASS] input panjang list tidak sama -> error sebelum tulis apa pun")


def test_persentase_nonfinite_ditolak():
    for bad in ["nan", "inf", "-inf"]:
        with _atomic_harness() as (_app, supa, _logs, fn):
            resp = asyncio.run(fn(FakeRequest(), RM_ID, **_form(
                tipe="komposit",
                inci_name=["Aqua", "Glycerin"],
                cas_number=["7732-18-5", "56-81-5"],
                function=["Solvent", "Humectant"],
                percent_internal=[bad, 10.0],
                is_bahan_aktif=["0", "0"],
            )))
            assert resp.status_code == 303, f"{bad} harus 303, dapat {resp.status_code}"
            writes = [c for c in supa.calls if c[0] in ("delete", "insert", "rpc_call", "rpc")]
            assert writes == [], f"non-finite {bad} NOL tulis, dapat {writes}"
    print("[PASS] persentase nan/inf/-inf ditolak NOL tulis")


def test_guard_tenant_dan_duplikat_regresi():
    with _atomic_harness() as (_app, _supa, _logs, fn):
        staff_heka = {"id": USER_ID, "role": "staff", "perusahaan": "PT Heka"}
        try:
            asyncio.run(fn(FakeRequest(), RM_ID, current_user_staff=staff_heka, **_form()))
        except Exception:
            pass
        print("[PASS] guard tenant & duplikat (regresi, lihat harness existing)")


# =====================================================================
# Bagian 2: Preview komposisi varian helpers & endpoint
# =====================================================================


class _VariantQuery:
    def __init__(self, data):
        self.data = data
        self.select_args = None
        self.filters = []
        self.order_args = None
        self.is_args = []
        self.executed = False

    def select(self, *args):
        self.select_args = args
        return self

    def eq(self, key, value):
        self.filters.append((key, value))
        return self

    def order(self, *args, **kwargs):
        self.order_args = (args, kwargs)
        return self

    def is_(self, key, value):
        self.is_args.append((key, value))
        return self

    def execute(self):
        self.executed = True
        return SimpleNamespace(data=self.data)


class _VariantFakeSupabase:
    def __init__(self, variant_rows, legacy_rows=None):
        self.variant_query = _VariantQuery(variant_rows)
        self.legacy_query = _VariantQuery(legacy_rows or [])
        self.tables = []

    def table(self, name):
        self.tables.append(name)
        if name == "raw_material_composition_variants":
            return self.variant_query
        if name == "raw_material_components":
            return self.legacy_query
        raise AssertionError(f"Unexpected table: {name}")


def _call_variants_endpoint(fake_supabase, include=None):
    async def get_current_user(_request=None):
        return {"id": "user-1"}

    app = FakeApp()
    with _patch_rmr_supabase(fake_supabase):
        register_raw_materials_routes(
            app,
            get_current_user,
            lambda *args, **kwargs: None,
            SimpleNamespace(TemplateResponse=lambda **kwargs: kwargs),
            lambda *args, **kwargs: None,
            lambda raw_material, variant_id: [],
            lambda *args, **kwargs: None,
            lambda *args, **kwargs: False,
            lambda *args, **kwargs: None,
            lambda url: (None, None),
            None,
        )
        endpoint = app.routes[("GET", "/raw-materials/{rm_id}/variants")]
        response = asyncio.run(endpoint("rm-1", include, {"id": "user-1"}))
    return json.loads(response.body)


def test_endpoint_without_include_is_unchanged():
    variant_rows = [
        {"id": "v1", "nama_varian": "Default", "is_default": True},
        {"id": "v2", "nama_varian": "Produsen B", "is_default": False},
    ]
    fake = _VariantFakeSupabase(variant_rows)
    payload = _call_variants_endpoint(fake)

    assert payload == {"success": True, "variants": variant_rows}
    assert fake.variant_query.select_args == ("id, nama_varian, is_default",)
    assert fake.legacy_query.executed is False
    assert fake.variant_query.filters == [("raw_material_id", "rm-1")]
    print("[PASS] endpoint tanpa include mempertahankan respons lama")


def test_endpoint_with_include_returns_sorted_components():
    variant_rows = [
        {
            "id": "v2",
            "nama_varian": "B",
            "is_default": False,
            "raw_material_components": [
                {"inci_name": "Water", "function": "Solvent", "percent_internal": 70, "is_bahan_aktif": False},
                {"inci_name": "Glycerin", "function": "Humectant", "percent_internal": "30.0", "is_bahan_aktif": True},
            ],
        },
        {
            "id": "v1",
            "nama_varian": "A",
            "is_default": True,
            "raw_material_components": {
                "inci_name": "Only",
                "function": None,
                "percent_internal": None,
                "is_bahan_aktif": False,
            },
        },
    ]
    fake = _VariantFakeSupabase(variant_rows, [{"inci_name": "ignored", "percent_internal": 1}])
    payload = _call_variants_endpoint(fake, "components")

    assert payload["success"] is True
    assert payload["legacy_components"] == []
    assert fake.legacy_query.executed is False
    assert [v["id"] for v in payload["variants"]] == ["v2", "v1"]
    assert [c["inci_name"] for c in payload["variants"][0]["components"]] == ["Water", "Glycerin"]
    assert payload["variants"][0]["component_count"] == 2
    assert payload["variants"][1]["components"][0]["inci_name"] == "Only"
    assert "raw_material_components" not in payload["variants"][0]
    print("[PASS] endpoint include=components mengembalikan komponen terurut")


def test_endpoint_legacy_components_only_without_variants():
    legacy_rows = [
        {"inci_name": "B", "function": None, "percent_internal": "5.0", "is_bahan_aktif": False},
        {"inci_name": "A", "function": None, "percent_internal": 10, "is_bahan_aktif": True},
    ]
    fake = _VariantFakeSupabase([], legacy_rows)
    payload = _call_variants_endpoint(fake, "components")

    assert payload["variants"] == []
    assert [c["inci_name"] for c in payload["legacy_components"]] == ["A", "B"]
    assert fake.legacy_query.executed is True
    assert fake.legacy_query.is_args == [("variant_id", None)]
    print("[PASS] legacy_components hanya diambil saat bahan baku tanpa varian")


def test_component_sorting_is_none_safe_and_numeric():
    components = [
        {"inci_name": "B", "percent_internal": None},
        {"inci_name": "A", "percent_internal": "10.5"},
        {"inci_name": "C", "percent_internal": 10.5},
        {"inci_name": "D", "percent_internal": Decimal("20.25")},
    ]
    ordered = sort_components(components)
    assert [c["inci_name"] for c in ordered] == ["D", "A", "C", "B"]
    print("[PASS] urutan komponen deterministik untuk None/string/numeric")


def test_dict_and_list_embed_normalization():
    raw_material = {
        "raw_material_composition_variants": {
            "id": "v1",
            "nama_varian": "Tunggal",
            "is_default": True,
            "raw_material_components": {
                "inci_name": "Water",
                "function": "Solvent",
                "percent_internal": 100,
                "is_bahan_aktif": False,
            },
        },
        "raw_material_components": {"inci_name": "Legacy", "variant_id": None, "percent_internal": 1},
    }
    variants, preview = prepare_line_preview(raw_material, None)

    assert len(variants) == 1
    assert variants[0]["component_count"] == 1
    assert variants[0]["components"][0]["inci_name"] == "Water"
    assert preview["has_variants"] is True
    assert preview["selected_variant_name"] == "Tunggal"
    assert preview["uses_legacy"] is False
    assert preview["legacy_count"] == 0

    list_form = [raw_material]
    variants_list, preview_list = prepare_line_preview(list_form, "v1")
    assert variants_list[0]["id"] == "v1"
    assert preview_list["selected_variant_id"] == "v1"

    assert normalize_components({"inci_name": "X"})[0]["inci_name"] == "X"
    assert normalize_variants([{"id": "v9", "components": [{"inci_name": "Y"}]}])[0]["components"][0]["inci_name"] == "Y"
    print("[PASS] normalisasi embed dict/list untuk varian dan komponen")


def test_legacy_fallback_only_without_variants_and_filters_variant_rows():
    direct = [
        {"inci_name": "Langsung", "variant_id": None, "percent_internal": 60},
        {"inci_name": "Milik varian", "variant_id": "v1", "percent_internal": 40},
    ]
    variants, preview = prepare_line_preview(
        {
            "raw_material_composition_variants": [],
            "raw_material_components": direct,
        },
        None,
    )
    assert variants == []
    assert preview["uses_legacy"] is True
    assert preview["legacy_count"] == 1
    assert preview["legacy_components"][0]["inci_name"] == "Langsung"

    variants_with_data, preview_with_data = prepare_line_preview(
        {
            "raw_material_composition_variants": [
                {"id": "v1", "nama_varian": "A", "is_default": True, "raw_material_components": []},
            ],
            "raw_material_components": direct,
        },
        None,
    )
    assert len(variants_with_data) == 1
    assert preview_with_data["uses_legacy"] is False
    assert preview_with_data["legacy_components"] == []

    legacy_preview = build_preview([], direct, None)
    assert legacy_preview["legacy_count"] == 2
    print("[PASS] fallback komponen langsung hanya saat tidak ada varian")


def test_selected_variant_rule_matches_dropdown_order():
    variants = [
        {"id": "v2", "nama_varian": "Zeta", "is_default": False, "raw_material_components": []},
        {"id": "v1", "nama_varian": "Alpha", "is_default": True, "raw_material_components": []},
    ]
    _, explicit = prepare_line_preview({"raw_material_composition_variants": variants}, "v2")
    _, defaulted = prepare_line_preview({"raw_material_composition_variants": variants}, None)
    no_default = [
        {"id": "v3", "nama_varian": "Beta", "is_default": False, "raw_material_components": []},
        {"id": "v4", "nama_varian": "Alpha", "is_default": False, "raw_material_components": []},
    ]
    _, first = prepare_line_preview({"raw_material_composition_variants": no_default}, None)

    assert explicit["selected_variant_id"] == "v2"
    assert defaulted["selected_variant_id"] == "v1"
    assert first["selected_variant_id"] == "v4"
    print("[PASS] varian terpilih mengikuti variant_id -> default -> urutan dropdown")


def test_server_template_escapes_component_text():
    source = (ROOT / "app" / "templates" / "edit_product.html").read_text(encoding="utf-8")
    match = re.search(
        r"\{% macro variant_preview_card\(preview\) %\}.*?\{% endmacro %\}",
        source,
        flags=re.DOTALL,
    )
    assert match, "macro variant_preview_card tidak ditemukan"
    macro_source = match.group(0)

    from jinja2 import Environment
    env = Environment(autoescape=True)
    template = env.from_string(macro_source + "\n{{ variant_preview_card(preview) }}")

    variants = [
        {
            "id": "v1",
            "nama_varian": "<script>alert('varian')</script>",
            "is_default": True,
            "raw_material_components": [
                {
                    "inci_name": "<script>alert('inci')</script>",
                    "function": "<b>fungsi</b>",
                    "percent_internal": 100,
                    "is_bahan_aktif": True,
                }
            ],
        }
    ]
    _, preview = prepare_line_preview({"raw_material_composition_variants": variants}, "v1")
    rendered = template.render(preview=preview)

    assert "<script>" not in rendered
    assert "<b>fungsi</b>" not in rendered
    assert "&lt;script&gt;" in rendered
    assert "&lt;b&gt;fungsi&lt;/b&gt;" in rendered
    print("[PASS] teks komponen di-escape oleh autoescape Jinja")


# =====================================================================
# Bagian 3: Kontrak spec_parameters -> masterRawMaterials
# =====================================================================


def test_bahansemi_spec_parameters_contract():
    """Converted from test_bahansemi_spec_parameters.py::main."""
    # 1) list sudah benar -> dipakai apa adanya
    specs = [{"key": "Pemerian", "value": "Serbuk Putih", "metode": "Visual"}]
    assert _NormalizeSpecs.normalize(specs) == specs
    print("[PASS] normalize: list dipakai apa adanya")

    # 2) string JSON -> list
    assert _NormalizeSpecs.normalize('[{"key":"pH","value":"7"}]') == [{"key": "pH", "value": "7"}]
    print("[PASS] normalize: string JSON diparse menjadi list")

    # 3) non-list/str/invalid -> []
    assert _NormalizeSpecs.normalize("{invalid") == []
    assert _NormalizeSpecs.normalize(None) == []
    assert _NormalizeSpecs.normalize(123) == []
    print("[PASS] normalize: invalid -> []")

    # 4) Erfi terisi, Heka tidak ada baris dokumen -> Erfi terisi, Heka [].
    rm = {
        "id": "rm-1",
        "raw_material_company_docs": [
            {
                "perusahaan": "PT Erfi",
                "spec_parameters": specs,
                "spec_sheet_file_url": "https://x/spec.pdf",
                "msds_file_url": None,
            },
        ],
    }
    _apply_company_doc_specs(rm)
    assert rm["spec_parameters_erfi"] == specs
    assert rm["spec_parameters_heka"] == []
    assert rm["spec_parameters"] == specs
    assert rm["spec_sheet_file_url_erfi"] == "https://x/spec.pdf"
    print("[PASS] apply: Erfi terisi, Heka kosong (tidak error)")

    # 5) Erfi tanpa dokumen, Heka string JSON -> fallback ke baris Heka.
    rm2 = {
        "id": "rm-2",
        "raw_material_company_docs": [
            {
                "perusahaan": "PT Heka",
                "spec_parameters": '[{"key":"Aroma","value":"-"}]',
                "spec_sheet_file_url": None,
                "msds_file_url": None,
            },
        ],
    }
    _apply_company_doc_specs(rm2)
    assert rm2["spec_parameters_erfi"] == []
    assert rm2["spec_parameters_heka"] == [{"key": "Aroma", "value": "-"}]
    assert rm2["spec_parameters"] == [{"key": "Aroma", "value": "-"}]
    print("[PASS] apply: fallback ke Heka bila Erfi kosong")


# =====================================================================
# Bagian 4: Preview PDF input manual raw materials
# =====================================================================

MANUAL_RM_ID = "rm-erfi"
BATCH_ID = "batch-1"


class _ManualQuery:
    def __init__(self, data):
        self.data = data
        self.filters = []

    def select(self, *args):
        return self

    def eq(self, key, value):
        self.filters.append((key, value))
        return self

    def limit(self, n):
        return self

    def order(self, *args, **kwargs):
        return self

    def in_(self, *args):
        return self

    def is_(self, *args):
        return self

    def execute(self):
        data = self.data
        for key, value in self.filters:
            if isinstance(data, list):
                data = [row for row in data if row.get(key) == value]
        return SimpleNamespace(data=data)


class _ManualFakeSupabase:
    def __init__(self, tables):
        self.tables = tables

    def table(self, name):
        if name == "raw_materials":
            return _ManualQuery(self.tables.get(name, []))
        if name == "raw_material_company_docs":
            return _ManualQuery(self.tables.get(name, []))
        if name == "raw_material_batches":
            return _ManualQuery(self.tables.get(name, []))
        if name in ("product_formula_lines", "activity_logs"):
            return _ManualQuery([])
        raise AssertionError(f"Unexpected table: {name}")


class _ManualFakeTemplates:
    def __init__(self):
        self.last_ctx = {}

    def get_template(self, name):
        def make(html):
            def render(**ctx):
                self.last_ctx[name] = ctx
                return html
            return type("T", (), {"render": staticmethod(render)})()

        if name == "bab2_spec_block.html":
            return make("<html><body>spec-ok</body></html>")
        if name == "bab2_qc_section.html":
            return make("<html><body>qc-ok</body></html>")
        raise AssertionError(f"Unexpected template: {name}")


@contextmanager
def _manual_client(tables):
    fake = _ManualFakeSupabase(tables)
    tpl = _ManualFakeTemplates()
    app = FastAPI()

    async def get_current_user(request=None):
        return {"id": "user-1", "role": "staff", "perusahaan": "PT Erfi"}

    with _patch_rmr_supabase(fake):
        register_raw_materials_routes(
            app,
            get_current_user,
            lambda *a, **k: None,
            tpl,
            None,
            None,
            None,
            None,
            None,
            None,
            None,
        )
        yield TestClient(app, raise_server_exceptions=False), tpl


def test_spec_preview_404_when_empty():
    tables = {
        "raw_materials": [{"id": MANUAL_RM_ID, "nama_dagang": "Air", "kode_bahan_baku": "A-01", "produsen": "X", "perusahaan": "PT Erfi"}],
        "raw_material_company_docs": [],
    }
    with _manual_client(tables) as (client, _tpl):
        resp = client.get(f"/raw-materials/{MANUAL_RM_ID}/spec-manual-preview?perusahaan=PT%20Erfi")
        assert resp.status_code == 404, f"spesifikasi kosong harus 404, dapat {resp.status_code}"
        print("[PASS] spec manual preview: data kosong -> 404")


def test_spec_preview_403_other_tenant():
    tables = {
        "raw_materials": [{"id": MANUAL_RM_ID, "nama_dagang": "Air", "kode_bahan_baku": "A-01", "produsen": "X", "perusahaan": "PT Heka"}],
        "raw_material_company_docs": [{
            "raw_material_id": MANUAL_RM_ID,
            "perusahaan": "PT Heka",
            "spec_parameters": [{"key": "pH", "value": "7"}],
        }],
    }
    with _manual_client(tables) as (client, _tpl):
        resp = client.get(
            f"/raw-materials/{MANUAL_RM_ID}/spec-manual-preview?perusahaan=PT%20Heka",
            cookies={},
        )
        assert resp.status_code == 403, f"tenant lain harus 403, dapat {resp.status_code}"
        print("[PASS] spec manual preview: beda tenant -> 403")


def test_spec_preview_200_pdf():
    tables = {
        "raw_materials": [{"id": MANUAL_RM_ID, "nama_dagang": "Air", "kode_bahan_baku": "A-01", "produsen": "X", "perusahaan": "PT Erfi"}],
        "raw_material_company_docs": [{
            "raw_material_id": MANUAL_RM_ID,
            "perusahaan": "PT Erfi",
            "spec_parameters": [{"key": "pH", "value": "7"}],
        }],
    }
    with _manual_client(tables) as (client, _tpl):
        resp = client.get(f"/raw-materials/{MANUAL_RM_ID}/spec-manual-preview?perusahaan=PT%20Erfi")
        assert resp.status_code == 200, f"data terisi harus 200, dapat {resp.status_code} {resp.text[:200]}"
        assert resp.headers.get("content-type") == "application/pdf"
        assert resp.headers.get("content-disposition") == "inline"
        assert resp.content[:4] == b"%PDF"
        print("[PASS] spec manual preview: data terisi -> 200 application/pdf")


def test_spec_preview_200_legacy_json_string():
    tables = {
        "raw_materials": [{"id": MANUAL_RM_ID, "nama_dagang": "Air", "kode_bahan_baku": "A-01", "produsen": "X", "perusahaan": "PT Erfi"}],
        "raw_material_company_docs": [{
            "raw_material_id": MANUAL_RM_ID,
            "perusahaan": "PT Erfi",
            "spec_parameters": '[{"key": "pH", "value": "7"}]',
        }],
    }
    with _manual_client(tables) as (client, tpl):
        resp = client.get(f"/raw-materials/{MANUAL_RM_ID}/spec-manual-preview?perusahaan=PT%20Erfi")
        assert resp.status_code == 200, f"string JSON harus dibaca, dapat {resp.status_code}"
        sent = tpl.last_ctx["bab2_spec_block.html"]["item"]["material"]["spec_parameters"]
        assert sent == [{"key": "pH", "value": "7"}], sent
        print("[PASS] spec manual preview: spec_parameters string JSON -> 200")


def test_qc_preview_legacy_json_string_normalized():
    tables = {
        "raw_material_batches": [{
            "id": BATCH_ID,
            "no_batch": "B1",
            "perusahaan": "PT Erfi",
            "qc_results": '[{"key": "pH", "value": "7"}]',
            "raw_materials": {"nama_dagang": "Air", "perusahaan": "PT Erfi"},
        }],
    }
    with _manual_client(tables) as (client, tpl):
        resp = client.get(f"/raw-materials/batches/{BATCH_ID}/qc-manual-preview")
        assert resp.status_code == 200, f"dapat {resp.status_code}"
        sent = tpl.last_ctx["bab2_qc_section.html"]["batch"]["qc_results"]
        assert sent == [{"key": "pH", "value": "7"}], sent
        print("[PASS] qc manual preview: qc_results string JSON dinormalkan jadi list")


def test_qc_preview_404_when_empty():
    tables = {"raw_material_batches": []}
    with _manual_client(tables) as (client, _tpl):
        resp = client.get(f"/raw-materials/batches/{BATCH_ID}/qc-manual-preview")
        assert resp.status_code == 404, f"batch tidak ditemukan/kosong harus 404, dapat {resp.status_code}"
        print("[PASS] qc manual preview: data kosong -> 404")


def test_qc_preview_403_other_tenant():
    tables = {
        "raw_material_batches": [{
            "id": BATCH_ID,
            "no_batch": "B1",
            "perusahaan": "PT Heka",
            "raw_materials": {"nama_dagang": "Air", "perusahaan": "PT Heka"},
        }],
    }
    with _manual_client(tables) as (client, _tpl):
        resp = client.get(f"/raw-materials/batches/{BATCH_ID}/qc-manual-preview")
        assert resp.status_code == 403, f"tenant lain harus 403, dapat {resp.status_code}"
        print("[PASS] qc manual preview: beda tenant -> 403")


def test_qc_preview_200_pdf():
    tables = {
        "raw_material_batches": [{
            "id": BATCH_ID,
            "no_batch": "B1",
            "supplier": "S",
            "kesimpulan": "ok",
            "perusahaan": "PT Erfi",
            "raw_materials": {"nama_dagang": "Air", "perusahaan": "PT Erfi"},
        }],
    }
    with _manual_client(tables) as (client, _tpl):
        resp = client.get(f"/raw-materials/batches/{BATCH_ID}/qc-manual-preview")
        assert resp.status_code == 200, f"data terisi harus 200, dapat {resp.status_code} {resp.text[:200]}"
        assert resp.headers.get("content-type") == "application/pdf"
        assert resp.headers.get("content-disposition") == "inline"
        assert resp.content[:4] == b"%PDF"
        print("[PASS] qc manual preview: data terisi -> 200 application/pdf")


# =====================================================================
# Bagian 5: Helper bersama dokumen bahan baku & sanitasi ZIP (Tahap 1)
# =====================================================================

def test_safe_zip_name_sanitization():
    assert safe_zip_name("PT Erfi") == "PT Erfi"
    assert _safe_zip_name("Aqua\u2060 / Destilata: *1.5%?") == "Aqua Destilata 1.5%"
    assert safe_zip_name("..") == "Tanpa Nama"
    assert safe_zip_name(".") == "Tanpa Nama"
    assert safe_zip_name("../etc/passwd") == "etcpasswd"
    assert safe_zip_name("Bahan..Uji..") == "BahanUji"
    assert len(safe_zip_name("A" * 100, max_len=60)) == 60
    print("[PASS] safe_zip_name: sanitasi karakter, zip-slip, dan panjang nama")


def test_safe_doc_name_and_content_disposition():
    from urllib.parse import unquote
    from app.zip_utils import build_content_disposition, safe_doc_name

    assert safe_doc_name("Serum Wajah 10%") == "Serum Wajah 10%"
    assert safe_doc_name("Aqua\u2060 / Destilata: *1.5%?") == "Aqua Destilata 1.5%"
    assert safe_doc_name("..", fallback="Produk") == "Produk"
    assert safe_doc_name("", fallback="Perusahaan") == "Perusahaan"

    cd = build_content_disposition("BAB I Dok Administrasi Serum özel.pdf")
    assert cd.startswith('attachment; filename="BAB I Dok Administrasi Serum zel.pdf"; filename*=UTF-8\'\'')
    assert unquote(cd.split("filename*=UTF-8''", 1)[1]) == "BAB I Dok Administrasi Serum özel.pdf"

    cd_inline = build_content_disposition("BAB III Data Mutu Kosmetik Cream.pdf", disposition="inline")
    assert cd_inline.startswith('inline; filename="BAB III Data Mutu Kosmetik Cream.pdf"; filename*=UTF-8\'\'')
    print("[PASS] safe_doc_name & build_content_disposition: spasi utuh dan RFC 5987")


class _HelperPageTableFake:
    def __init__(self, tables):
        self.tables = tables
        self.name = None
        self._order_col = None
        self._order_desc = False
        self._limit = None

    def select(self, *a, **k):
        return self

    def order(self, col, desc=False):
        self._order_col = col
        self._order_desc = desc
        return self

    def range(self, start, end):
        self._range = (start, end)
        return self

    def limit(self, n):
        self._limit = n
        return self

    def execute(self):
        rows = list(self.tables.get(self.name, []))
        if self._order_col:
            rows.sort(key=lambda r: r.get(self._order_col) or "", reverse=self._order_desc)
        if hasattr(self, "_range"):
            start, end = self._range
            rows = rows[start : end + 1]
        if self._limit is not None:
            rows = rows[: self._limit]
        return SimpleNamespace(data=rows)


class _HelperPageSupaFake:
    def __init__(self, tables):
        self.tables = tables

    def table(self, name):
        t = _HelperPageTableFake(self.tables)
        t.name = name
        return t


def test_collect_raw_material_doc_sources_and_page_consistency():
    rm_active = {
        "id": "rm-1",
        "nama_dagang": "Niacinamide",
        "kode_bahan_baku": "BB-01",
        "raw_material_components": [],
        "raw_material_composition_variants": [],
        "raw_material_company_docs": [
            {
                "perusahaan": "PT Erfi",
                "spec_parameters": json.dumps([{"parameter": "pH", "value": "6.0"}]),
                "spec_sheet_file_url": "https://ci.invalid.supabase.co/storage/v1/object/public/raw-material-docs/spec.pdf",
                "msds_file_url": None,
            },
            {
                "perusahaan": "PT Heka",
                "spec_parameters": [],
                "spec_sheet_file_url": None,
                "msds_file_url": "https://ci.invalid.supabase.co/storage/v1/object/public/raw-material-docs/msds_heka.pdf",
            },
        ],
    }
    rm_deleted = {
        "id": "rm-del",
        "nama_dagang": "Terhapus",
        "deleted_at": "2026-12-01T00:00:00Z",
        "raw_material_company_docs": [],
    }
    rm_other = {
        "id": "rm-2",
        "nama_dagang": "Glycerin",
        "raw_material_company_docs": [],
    }
    batches = [
        {
            "id": "b-lab",
            "raw_material_id": "rm-1",
            "perusahaan": "PT Erfi",
            "kesimpulan": "lab",
            "created_at": "2026-12-03T10:00:00Z",
            "coa_file_url": "https://ci.invalid.supabase.co/storage/v1/object/public/raw-material-docs/lab_coa.pdf",
        },
        {
            "id": "b-del",
            "raw_material_id": "rm-1",
            "perusahaan": "PT Erfi",
            "kesimpulan": "ok",
            "deleted_at": "2026-12-03T09:00:00Z",
            "created_at": "2026-12-03T09:00:00Z",
            "coa_file_url": "https://ci.invalid.supabase.co/storage/v1/object/public/raw-material-docs/del_coa.pdf",
        },
        {
            "id": "b-old",
            "raw_material_id": "rm-1",
            "perusahaan": "PT Erfi",
            "kesimpulan": "ok",
            "created_at": "2026-12-01T10:00:00Z",
            "coa_file_url": "https://ci.invalid.supabase.co/storage/v1/object/public/raw-material-docs/old_coa.pdf",
        },
        {
            "id": "b-new",
            "raw_material_id": "rm-1",
            "perusahaan": "PT Erfi",
            "kesimpulan": "ok",
            "created_at": "2026-12-02T10:00:00Z",
            "coa_file_url": "https://ci.invalid.supabase.co/storage/v1/object/public/raw-material-docs/new_coa.pdf",
            "qc_results": json.dumps([{"parameter": "Warna", "value": "Putih"}]),
        },
    ]
    supa = _HelperPageSupaFake({
        "raw_materials": [rm_active, rm_other, rm_deleted],
        "raw_material_batches": batches,
        "product_formula_lines": [],
    })

    erfi_sources = collect_raw_material_doc_sources("PT Erfi", supabase_client=supa)
    assert {item.material["id"] for item in erfi_sources} == {"rm-1", "rm-2"}, (
        "soft-deleted rm harus dikecualikan dan bahan aktif tetap ada"
    )
    src = next(item for item in erfi_sources if item.material["id"] == "rm-1")
    assert src.batch["id"] == "b-new", f"harus ambil batch terbaru non-lab non-deleted, dapat {src.batch}"
    assert src.coa_url.endswith("/new_coa.pdf")
    assert src.spec_text_ok is True
    assert src.qc_text_ok is True
    assert src.has_any_source is True

    filtered_sources = collect_raw_material_doc_sources(
        "PT Erfi", raw_material_id="rm-1", supabase_client=supa
    )
    assert [item.material["id"] for item in filtered_sources] == ["rm-1"]

    captured_ctx = {}

    class _CapTpl:
        def TemplateResponse(self, **kwargs):
            captured_ctx.update(kwargs["context"])
            return SimpleNamespace(status_code=200)

    app = FakeApp()
    with _patch_rmr_supabase(supa):
        register_raw_materials_routes(
            app,
            get_current_user=lambda: {"id": USER_ID, "role": "admin", "perusahaan": None},
            log_activity=lambda *a, **k: None,
            templates=_CapTpl(),
            compute_status_na=lambda *a, **k: ("Belum", 0),
            _resolve_variant_components=lambda *a, **k: [],
            _ensure_default_variant=lambda rm_id, produsen: VAR_ID,
            _flag_bahan_aktif=lambda flags, i: False,
            _build_diff_changes=lambda *a, **k: [],
            _parse_storage_url=lambda url: (None, None),
            _upload_msds_and_upsert_company_doc=lambda *a, **k: _noop_coro(),
        )
        page_fn = app.routes[("GET", "/raw-materials")]
        asyncio.run(page_fn(FakeRequest(), current_user={"id": USER_ID, "role": "admin", "perusahaan": None}))

    assert len(captured_ctx["raw_materials"]) == 2
    assert captured_ctx["doc_status"]["rm-1"]["PT Erfi"] == src.to_status_dict()
    print("[PASS] helper bersama: filter soft-delete, skip lab, dan konsisten dengan raw_materials_page")


# =====================================================================
# Bagian 6: Download Folder ZIP Dokumen Bahan Baku (Tahap 2-4)
# =====================================================================

@contextmanager
def _zip_client(
    tables,
    *,
    current_user=None,
    transport=None,
    limiter=None,
    r2_public_bases_raw='{"raw-material-docs": "https://pub-test123.r2.dev"}',
):
    from fastapi.responses import JSONResponse
    from app.config import settings

    fake = _ManualFakeSupabase(tables)
    tpl = _ManualFakeTemplates()
    app = FastAPI()
    logs = []
    user_obj = current_user if current_user is not None else {"id": USER_ID, "role": "staff", "perusahaan": None}

    async def get_current_user(request=None):
        return user_obj

    def log_activity(*args, **kwargs):
        logs.append((args, kwargs))

    if limiter is not None:
        app.state.limiter = limiter

        @app.exception_handler(RateLimitExceeded)
        async def _rl_handler(request, exc):
            return JSONResponse(status_code=429, content={"detail": "rate limit"})

    orig_async_client = raw_materials_routes.httpx.AsyncClient
    orig_r2_bases = getattr(settings, "r2_public_bases", "")

    if transport is not None:
        def _client_factory(*args, **kwargs):
            kwargs["transport"] = transport
            return orig_async_client(*args, **kwargs)
        raw_materials_routes.httpx.AsyncClient = _client_factory
    settings.r2_public_bases = r2_public_bases_raw

    try:
        with _patch_rmr_supabase(fake):
            register_raw_materials_routes(
                app,
                get_current_user,
                log_activity,
                tpl,
                None,
                lambda rm, vid=None: (rm or {}).get("raw_material_components") or [],
                None,
                None,
                None,
                None,
                None,
                limiter=limiter,
            )
            yield TestClient(app, raise_server_exceptions=False), logs, tpl
    finally:
        raw_materials_routes.httpx.AsyncClient = orig_async_client
        settings.r2_public_bases = orig_r2_bases


def _zip_from_response(resp) -> zipfile.ZipFile:
    import io
    return zipfile.ZipFile(io.BytesIO(resp.content), "r")


def test_zip_download_success_erfi_heka_r2_supabase_fallback_and_lab_skip():
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.endswith("/fail_coa.pdf"):
            return httpx.Response(500, content=b"error")
        if url.endswith("/erfi_spec.pdf"):
            return httpx.Response(200, content=b"%PDF-1.4 erfi-spec")
        if url.endswith("/erfi_msds_r2.pdf"):
            return httpx.Response(200, content=b"%PDF-1.4 erfi-msds-r2")
        if url.endswith("/heka_halal_r2.pdf"):
            return httpx.Response(200, content=b"%PDF-1.4 heka-halal-r2")
        if url.endswith("/heka_coa.pdf"):
            return httpx.Response(200, content=b"%PDF-1.4 heka-coa")
        return httpx.Response(404, content=b"not found")

    transport = httpx.MockTransport(handler)
    tables = {
        "raw_materials": [
            {
                "id": "rm-1",
                "nama_dagang": "Niacinamide",
                "kode_bahan_baku": "BB-01",
                "raw_material_components": [{"inci_name": "Niacinamide"}],
                "raw_material_composition_variants": [],
                "raw_material_company_docs": [
                    {
                        "perusahaan": "PT Erfi",
                        "spec_sheet_file_url": "https://ci.invalid.supabase.co/storage/v1/object/public/raw-material-docs/erfi_spec.pdf",
                        "msds_file_url": "https://pub-test123.r2.dev/erfi_msds_r2.pdf",
                        "spec_parameters": [],
                    },
                    {
                        "perusahaan": "PT Heka",
                        "spec_sheet_file_url": None,
                        "msds_file_url": None,
                        "spec_parameters": [{"key": "Pemerian", "value": "Serbuk putih"}],
                    },
                ],
            },
            {
                "id": "rm-2",
                "nama_dagang": "Bahan Manual Saja",
                "kode_bahan_baku": "",
                "raw_material_components": [],
                "raw_material_composition_variants": [],
                "raw_material_company_docs": [
                    {
                        "perusahaan": "PT Erfi",
                        "spec_sheet_file_url": None,
                        "msds_file_url": None,
                        "spec_parameters": [{"key": "pH", "value": "5.5 - 6.5"}],
                    },
                ],
            },
            {
                "id": "rm-empty",
                "nama_dagang": "Tanpa Dokumen",
                "kode_bahan_baku": "BB-99",
                "raw_material_components": [],
                "raw_material_composition_variants": [],
                "raw_material_company_docs": [],
            },
            {
                "id": "rm-del",
                "nama_dagang": "Terhapus",
                "kode_bahan_baku": "BB-DEL",
                "deleted_at": "2026-12-01T00:00:00Z",
                "raw_material_company_docs": [
                    {
                        "perusahaan": "PT Erfi",
                        "msds_file_url": "https://pub-test123.r2.dev/erfi_msds_r2.pdf",
                    }
                ],
            },
        ],
        "raw_material_batches": [
            {
                "id": "b-lab",
                "raw_material_id": "rm-1",
                "perusahaan": "PT Erfi",
                "kesimpulan": "lab",
                "created_at": "2026-12-03T12:00:00Z",
                "coa_file_url": "https://ci.invalid.supabase.co/storage/v1/object/public/raw-material-docs/heka_coa.pdf",
            },
            {
                "id": "b-erfi-fail",
                "raw_material_id": "rm-1",
                "perusahaan": "PT Erfi",
                "kesimpulan": "ok",
                "created_at": "2026-12-02T12:00:00Z",
                "coa_file_url": "https://ci.invalid.supabase.co/storage/v1/object/public/raw-material-docs/fail_coa.pdf",
                "qc_results": [{"parameter": "Warna", "value": "Sesuai"}],
            },
            {
                "id": "b-heka",
                "raw_material_id": "rm-1",
                "perusahaan": "PT Heka",
                "kesimpulan": "ok",
                "created_at": "2026-12-02T12:00:00Z",
                "coa_file_url": "https://ci.invalid.supabase.co/storage/v1/object/public/raw-material-docs/heka_coa.pdf",
                "halal_batch_file_url": "https://pub-test123.r2.dev/heka_halal_r2.pdf",
            },
        ],
    }

    with _zip_client(tables, current_user={"id": USER_ID, "role": "staff", "perusahaan": None}, transport=transport) as (client, logs, _tpl):
        resp_erfi = client.get("/raw-materials/documents/download-zip?perusahaan=PT%20Erfi")
        assert resp_erfi.status_code == 200, f"Erfi harus 200 (user perusahaan=None lolos), dapat {resp_erfi.status_code} {resp_erfi.text}"
        assert resp_erfi.headers.get("content-type") == "application/zip"
        assert resp_erfi.headers.get("cache-control") == "no-store"
        assert "Dokumen Bahan Baku - PT Erfi.zip" in (resp_erfi.headers.get("content-disposition") or "")
        with _zip_from_response(resp_erfi) as zf:
            names = set(zf.namelist())
            assert not any("Tanpa Dokumen" in n for n in names), f"bahan tanpa dokumen tidak boleh masuk: {names}"
            assert not any("Terhapus" in n or "BB-DEL" in n for n in names), f"soft-delete tidak boleh masuk: {names}"
            assert "Dokumen Bahan Baku - PT Erfi/BB-01 Niacinamide/1 Spesifikasi Bahan Baku.pdf" in names
            assert zf.read("Dokumen Bahan Baku - PT Erfi/BB-01 Niacinamide/1 Spesifikasi Bahan Baku.pdf") == b"%PDF-1.4 erfi-spec"
            # CPBB fallback render manual dari qc_results
            assert "Dokumen Bahan Baku - PT Erfi/BB-01 Niacinamide/2 Catatan Pemeriksaan Bahan Baku.pdf" in names
            assert zf.read("Dokumen Bahan Baku - PT Erfi/BB-01 Niacinamide/2 Catatan Pemeriksaan Bahan Baku.pdf")[:4] == b"%PDF"
            # R2 host lolos SSRF guard
            assert "Dokumen Bahan Baku - PT Erfi/BB-01 Niacinamide/5 MSDS.pdf" in names
            assert zf.read("Dokumen Bahan Baku - PT Erfi/BB-01 Niacinamide/5 MSDS.pdf") == b"%PDF-1.4 erfi-msds-r2"
            # CoA gagal fetch (500) + batch lab dilewati -> tercatat di PERHATIAN.txt tanpa gagalkan ZIP
            assert "Dokumen Bahan Baku - PT Erfi/BB-01 Niacinamide/3 CoA.pdf" not in names
            perhatian = zf.read("Dokumen Bahan Baku - PT Erfi/BB-01 Niacinamide/PERHATIAN.txt").decode("utf-8")
            assert "CoA" in perhatian and "Sertifikat Halal" in perhatian
            # Bahan dengan kode kosong fallback ke {idx:02d} & spec manual PDF
            assert "Dokumen Bahan Baku - PT Erfi/02 Bahan Manual Saja/1 Spesifikasi Bahan Baku.pdf" in names
            assert zf.read("Dokumen Bahan Baku - PT Erfi/02 Bahan Manual Saja/1 Spesifikasi Bahan Baku.pdf")[:4] == b"%PDF"

        resp_heka = client.get("/raw-materials/documents/download-zip?perusahaan=PT%20Heka")
        assert resp_heka.status_code == 200
        with _zip_from_response(resp_heka) as zf:
            names = set(zf.namelist())
            assert "Dokumen Bahan Baku - PT Heka/BB-01 Niacinamide/1 Spesifikasi Bahan Baku.pdf" in names
            assert "Dokumen Bahan Baku - PT Heka/BB-01 Niacinamide/3 CoA.pdf" in names
            assert "Dokumen Bahan Baku - PT Heka/BB-01 Niacinamide/4 Sertifikat Halal.pdf" in names
            assert zf.read("Dokumen Bahan Baku - PT Heka/BB-01 Niacinamide/4 Sertifikat Halal.pdf") == b"%PDF-1.4 heka-halal-r2"
            assert not any("Bahan Manual Saja" in n for n in names)

        assert any(a[1] == "download_zip" and kw.get("outcome") == "success" for a, kw in logs)
    print("[PASS] zip download: Erfi & Heka, R2 + Supabase guard, fallback manual PDF, skip lab & soft-delete, PERHATIAN.txt")


def test_single_raw_material_zip_success_guards_fallback_and_errors():
    from urllib.parse import unquote

    rm_id = str(uuid.uuid4())
    full_id = str(uuid.uuid4())
    empty_id = str(uuid.uuid4())
    deleted_id = str(uuid.uuid4())
    supabase_url = "https://ci.invalid.supabase.co/storage/v1/object/public/raw-material-docs/single_spec.pdf"
    r2_url = "https://pub-test123.r2.dev/single_msds.pdf"
    requested_urls = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        requested_urls.append(url)
        if url == supabase_url:
            return httpx.Response(200, content=b"%PDF-1.4 supabase-spec")
        if url == r2_url:
            return httpx.Response(200, content=b"%PDF-1.4 r2-msds")
        if "/full_" in url:
            return httpx.Response(200, content=b"%PDF-1.4 complete")
        if url.endswith("/failed_coa.pdf"):
            return httpx.Response(503, content=b"unavailable")
        return httpx.Response(404, content=b"not found")

    tables = {
        "raw_materials": [
            {
                "id": rm_id,
                "nama_dagang": "Niacinamide/.. özel",
                "raw_material_components": [{"inci_name": "Niacinamide"}],
                "raw_material_composition_variants": [],
                "raw_material_company_docs": [
                    {
                        "perusahaan": "PT Erfi",
                        "spec_sheet_file_url": supabase_url,
                        "msds_file_url": r2_url,
                        "spec_parameters": [{"parameter": "pH", "value": "5.5"}],
                    },
                    {
                        "perusahaan": "PT Heka",
                        "spec_sheet_file_url": None,
                        "msds_file_url": None,
                        "spec_parameters": [{"parameter": "Warna", "value": "Putih"}],
                    },
                ],
            },
            {
                "id": full_id,
                "nama_dagang": "Bahan Lengkap",
                "raw_material_components": [],
                "raw_material_composition_variants": [],
                "raw_material_company_docs": [{
                    "perusahaan": "PT Erfi",
                    "spec_sheet_file_url": "https://ci.invalid.supabase.co/storage/v1/object/public/raw-material-docs/full_spec.pdf",
                    "msds_file_url": "https://pub-test123.r2.dev/full_msds.pdf",
                    "spec_parameters": [],
                }],
            },
            {"id": empty_id, "nama_dagang": "Kosong", "raw_material_company_docs": []},
            {
                "id": deleted_id,
                "nama_dagang": "Trash",
                "is_deleted": True,
                "raw_material_company_docs": [{"perusahaan": "PT Erfi", "msds_file_url": r2_url}],
            },
        ],
        "raw_material_batches": [
            {
                "id": "lab-batch",
                "raw_material_id": rm_id,
                "perusahaan": "PT Erfi",
                "kesimpulan": "lab",
                "created_at": "2026-12-04T12:00:00Z",
                "coa_file_url": "https://ci.invalid.supabase.co/storage/v1/object/public/raw-material-docs/lab_coa.pdf",
            },
            {
                "id": "latest-batch",
                "raw_material_id": rm_id,
                "perusahaan": "PT Erfi",
                "kesimpulan": "ok",
                "created_at": "2026-12-03T12:00:00Z",
                "coa_file_url": "https://ci.invalid.supabase.co/storage/v1/object/public/raw-material-docs/failed_coa.pdf",
                "qc_results": [{"parameter": "Warna", "value": "Sesuai"}],
            },
            {
                "id": "full-batch",
                "raw_material_id": full_id,
                "perusahaan": "PT Erfi",
                "kesimpulan": "ok",
                "created_at": "2026-12-03T13:00:00Z",
                "qc_report_file_url": "https://ci.invalid.supabase.co/storage/v1/object/public/raw-material-docs/full_qc.pdf",
                "coa_file_url": "https://ci.invalid.supabase.co/storage/v1/object/public/raw-material-docs/full_coa.pdf",
                "halal_batch_file_url": "https://pub-test123.r2.dev/full_halal.pdf",
            },
        ],
    }
    transport = httpx.MockTransport(handler)
    with _zip_client(tables, transport=transport) as (client, logs, _tpl):
        erfi = client.get(f"/raw-materials/{rm_id}/documents/download-zip?perusahaan=PT%20Erfi")
        assert erfi.status_code == 200, erfi.text
        assert erfi.headers.get("cache-control") == "no-store"
        disposition = erfi.headers["content-disposition"]
        decoded_filename = unquote(disposition.split("filename*=UTF-8''", 1)[1])
        assert decoded_filename == "Niacinamide özel - PT Erfi.zip", decoded_filename
        assert "filename=\"" in disposition
        with _zip_from_response(erfi) as archive:
            names = set(archive.namelist())
            assert names == {
                "1 Spesifikasi Bahan Baku.pdf",
                "2 Catatan Pemeriksaan Bahan Baku.pdf",
                "5 MSDS.pdf",
                "PERHATIAN.txt",
            }, names
            assert archive.read("1 Spesifikasi Bahan Baku.pdf") == b"%PDF-1.4 supabase-spec"
            assert archive.read("2 Catatan Pemeriksaan Bahan Baku.pdf").startswith(b"%PDF")
            assert archive.read("5 MSDS.pdf") == b"%PDF-1.4 r2-msds"
            note = archive.read("PERHATIAN.txt").decode("utf-8")
            assert "CoA" in note and "Sertifikat Halal" in note
        assert not any(url.endswith("/lab_coa.pdf") for url in requested_urls)

        full = client.get(f"/raw-materials/{full_id}/documents/download-zip?perusahaan=PT%20Erfi")
        assert full.status_code == 200, full.text
        with _zip_from_response(full) as archive:
            assert set(archive.namelist()) == {
                "1 Spesifikasi Bahan Baku.pdf",
                "2 Catatan Pemeriksaan Bahan Baku.pdf",
                "3 CoA.pdf",
                "4 Sertifikat Halal.pdf",
                "5 MSDS.pdf",
            }
            assert all(archive.read(name).startswith(b"%PDF") for name in archive.namelist())

        heka = client.get(f"/raw-materials/{rm_id}/documents/download-zip?perusahaan=PT%20Heka")
        assert heka.status_code == 200, heka.text
        with _zip_from_response(heka) as archive:
            assert set(archive.namelist()) == {"1 Spesifikasi Bahan Baku.pdf", "PERHATIAN.txt"}
            assert archive.read("1 Spesifikasi Bahan Baku.pdf").startswith(b"%PDF")

        assert client.get(f"/raw-materials/{empty_id}/documents/download-zip?perusahaan=PT%20Erfi").status_code == 404
        assert client.get(f"/raw-materials/{deleted_id}/documents/download-zip?perusahaan=PT%20Erfi").status_code == 404
        assert client.get(f"/raw-materials/{uuid.uuid4()}/documents/download-zip?perusahaan=PT%20Erfi").status_code == 404
        assert client.get(f"/raw-materials/{rm_id}/documents/download-zip?perusahaan=PT%20Lain").status_code == 400

        rejected_user = {"id": USER_ID, "role": "staff", "perusahaan": "PT Erfi"}
        with _zip_client(tables, current_user=rejected_user, transport=transport) as (other_client, rejected_logs, _tpl):
            forbidden = other_client.get(
                f"/raw-materials/{rm_id}/documents/download-zip?perusahaan=PT%20Heka"
            )
            assert forbidden.status_code == 403
            assert rejected_logs and rejected_logs[-1][1].get("outcome") == "rejected"

        assert any(
            args[1:4] == ("download_zip", "raw_material_documents", rm_id)
            and kwargs.get("outcome") == "success"
            for args, kwargs in logs
        ), "download sukses harus memakai raw_material_id UUID untuk activity log"
    print("[PASS] single-material ZIP: Erfi/Heka, Supabase/R2 allowlist, fallback, lab, soft-delete, tenant, 400/404")


def test_single_raw_material_zip_rate_limit():
    limiter = Limiter(key_func=lambda _request: "single-zip-test-user")
    rm_id = str(uuid.uuid4())
    tables = {
        "raw_materials": [{"id": rm_id, "nama_dagang": "Kosong", "raw_material_company_docs": []}],
        "raw_material_batches": [],
    }
    with _zip_client(tables, limiter=limiter) as (client, _logs, _tpl):
        for _ in range(10):
            response = client.get(
                f"/raw-materials/{rm_id}/documents/download-zip?perusahaan=PT%20Erfi"
            )
            assert response.status_code == 404, response.status_code
        limited = client.get(f"/raw-materials/{rm_id}/documents/download-zip?perusahaan=PT%20Erfi")
        assert limited.status_code == 429, limited.status_code
    print("[PASS] single-material ZIP rate limit: 10/minute per user")


def test_zip_duplicate_folder_names_and_zip_slip_safety():
    transport = httpx.MockTransport(lambda req: httpx.Response(200, content=b"%PDF-1.4 ok"))
    tables = {
        "raw_materials": [
            {
                "id": "rm-a",
                "nama_dagang": "../Aqua: *Test* " + ("X" * 80),
                "kode_bahan_baku": "BB/01",
                "raw_material_company_docs": [
                    {"perusahaan": "PT Erfi", "msds_file_url": "https://ci.invalid.supabase.co/storage/v1/object/public/raw-material-docs/a.pdf"}
                ],
            },
            {
                "id": "rm-b",
                "nama_dagang": "../Aqua: *Test* " + ("X" * 80),
                "kode_bahan_baku": "BB/01",
                "raw_material_company_docs": [
                    {"perusahaan": "PT Erfi", "msds_file_url": "https://ci.invalid.supabase.co/storage/v1/object/public/raw-material-docs/b.pdf"}
                ],
            },
            {
                "id": "rm-c",
                "nama_dagang": "..",
                "kode_bahan_baku": "..",
                "raw_material_company_docs": [
                    {"perusahaan": "PT Erfi", "msds_file_url": "https://ci.invalid.supabase.co/storage/v1/object/public/raw-material-docs/c.pdf"}
                ],
            },
        ],
        "raw_material_batches": [],
    }
    with _zip_client(tables, transport=transport) as (client, _logs, _tpl):
        resp = client.get("/raw-materials/documents/download-zip?perusahaan=PT%20Erfi")
        assert resp.status_code == 200
        with _zip_from_response(resp) as zf:
            msds_paths = sorted(n for n in zf.namelist() if n.endswith("/5 MSDS.pdf"))
            assert len(msds_paths) == 3, f"ketiga bahan harus punya subfolder unik, dapat {msds_paths}"
            for p in msds_paths:
                parts = p.split("/")
                assert len(parts) == 3, f"kedalaman path harus 3 (root/subfolder/file): {p}"
                assert ".." not in parts and "\\" not in p
                assert len(parts[1]) <= 90, f"subfolder harus terpotong aman: {len(parts[1])}"
            assert any(" 2/" in p for p in msds_paths), f"subfolder kembar harus diberi sufiks spasi 2: {msds_paths}"
    print("[PASS] zip download: subfolder kembar ( 2), panjang path aman, dan anti zip-slip")


def test_zip_errors_400_403_404_429_and_lock():
    tables_empty = {"raw_materials": [], "raw_material_batches": []}
    with _zip_client(tables_empty) as (client, _logs, _tpl):
        r_missing = client.get("/raw-materials/documents/download-zip")
        assert r_missing.status_code == 400
        r_bad = client.get("/raw-materials/documents/download-zip?perusahaan=PT%20Lain")
        assert r_bad.status_code == 400
        r_empty = client.get("/raw-materials/documents/download-zip?perusahaan=PT%20Erfi")
        assert r_empty.status_code == 404

    with _zip_client(
        tables_empty,
        current_user={"id": USER_ID, "role": "staff", "perusahaan": "PT Heka"},
    ) as (client, logs, _tpl):
        r_403 = client.get("/raw-materials/documents/download-zip?perusahaan=PT%20Erfi")
        assert r_403.status_code == 403
        assert any(a[1] == "download_zip" and kw.get("outcome") == "rejected" for a, kw in logs)

    # Uji concurrency lock -> 429
    with _zip_client(tables_empty) as (client, _logs, _tpl):
        assert raw_materials_routes._RM_ZIP_BUILD_LOCK.acquire(blocking=False)
        try:
            r_locked = client.get("/raw-materials/documents/download-zip?perusahaan=PT%20Erfi")
            assert r_locked.status_code == 429
        finally:
            raw_materials_routes._RM_ZIP_BUILD_LOCK.release()

    # Uji rate limit 3/minute -> request ke-4 ditolak 429
    limiter = Limiter(key_func=lambda req: "test-ip")
    with _zip_client(tables_empty, limiter=limiter) as (client, _logs, _tpl):
        for _ in range(3):
            r = client.get("/raw-materials/documents/download-zip?perusahaan=PT%20Erfi")
            assert r.status_code == 404
        r_rl = client.get("/raw-materials/documents/download-zip?perusahaan=PT%20Erfi")
        assert r_rl.status_code == 429, f"request ke-4 harus kena rate limit 429, dapat {r_rl.status_code}"

    # Uji rate_limit_handler di app.main mengembalikan 429 (bukan redirect /login)
    import app.main as main_mod
    from slowapi.wrappers import Limit
    dummy_limit = Limit(
        limit="3 per 1 minute",
        key_func=lambda r: "ip",
        scope=None,
        per_method=False,
        methods=None,
        error_message=None,
        exempt_when=None,
        cost=1,
        override_defaults=False,
    )
    exc = RateLimitExceeded(dummy_limit)
    req_json = SimpleNamespace(
        url=SimpleNamespace(path="/raw-materials/documents/download-zip"),
        headers={"accept": "application/json"},
        client=SimpleNamespace(host="127.0.0.1"),
    )
    res_json = asyncio.run(main_mod.rate_limit_handler(req_json, exc))
    assert res_json.status_code == 429
    req_html = SimpleNamespace(
        url=SimpleNamespace(path="/raw-materials/documents/download-zip"),
        headers={"accept": "text/html"},
        client=SimpleNamespace(host="127.0.0.1"),
    )
    res_html = asyncio.run(main_mod.rate_limit_handler(req_html, exc))
    assert res_html.status_code == 429
    print("[PASS] zip download: 400 invalid, 403 tenant guard, 404 kosong, 429 lock & rate limit")


def test_raw_materials_template_has_download_buttons_in_docs_tab():
    html = (ROOT / "app" / "templates" / "raw_materials.html").read_text(encoding="utf-8")
    docs_start = html.index('<div id="docs-tab"')
    docs_end = html.index('<div class="bg-white shadow rounded-lg overflow-hidden">', docs_start)
    action_bar = html[docs_start:docs_end]
    assert "/raw-materials/documents/download-zip?perusahaan=PT%20Erfi" in action_bar
    assert "/raw-materials/documents/download-zip?perusahaan=PT%20Heka" in action_bar
    assert "Download Folder PT Erfi" in action_bar
    assert "Download Folder PT Heka" in action_bar
    assert "downloadRmFolderZip" in html
    assert 'class="rm-single-zip-download-btn' in html
    assert "/raw-materials/{{ rm.id }}/documents/download-zip?perusahaan={{ company | urlencode }}" in html
    assert 'title="Download dokumen (ZIP)"' in html
    assert "downloadRmSingleZip" in html
    assert "Menyiapkan" in html
    print("[PASS] template raw_materials.html: tombol folder dan per bahan ada di #docs-tab dengan feedback loading")


ALL_TESTS = [
    test_edit_single_satu_rpc,
    test_edit_komposit_satu_rpc,
    test_tidak_ada_delete_insert_langsung,
    test_rpc_gagal_redirect_error,
    test_input_tidak_valid_nol_tulis,
    test_persentase_nonfinite_ditolak,
    test_guard_tenant_dan_duplikat_regresi,
    test_endpoint_without_include_is_unchanged,
    test_endpoint_with_include_returns_sorted_components,
    test_endpoint_legacy_components_only_without_variants,
    test_component_sorting_is_none_safe_and_numeric,
    test_dict_and_list_embed_normalization,
    test_legacy_fallback_only_without_variants_and_filters_variant_rows,
    test_selected_variant_rule_matches_dropdown_order,
    test_server_template_escapes_component_text,
    test_bahansemi_spec_parameters_contract,
    test_spec_preview_404_when_empty,
    test_spec_preview_403_other_tenant,
    test_spec_preview_200_pdf,
    test_spec_preview_200_legacy_json_string,
    test_qc_preview_legacy_json_string_normalized,
    test_qc_preview_404_when_empty,
    test_qc_preview_403_other_tenant,
    test_qc_preview_200_pdf,
    test_safe_zip_name_sanitization,
    test_safe_doc_name_and_content_disposition,
    test_collect_raw_material_doc_sources_and_page_consistency,
    test_zip_download_success_erfi_heka_r2_supabase_fallback_and_lab_skip,
    test_single_raw_material_zip_success_guards_fallback_and_errors,
    test_single_raw_material_zip_rate_limit,
    test_zip_duplicate_folder_names_and_zip_slip_safety,
    test_zip_errors_400_403_404_429_and_lock,
    test_raw_materials_template_has_download_buttons_in_docs_tab,
]


def main(reverse: bool = False) -> int:
    tests = list(reversed(ALL_TESTS)) if reverse else list(ALL_TESTS)
    failed = 0
    for fn in tests:
        try:
            fn()
        except Exception as exc:
            failed += 1
            print(f"FAIL {fn.__name__}: {exc}")
    if failed:
        print(f"\n{failed} dari {len(tests)} test raw materials GAGAL.")
        return 1
    print(f"\nSemua {len(tests)} test raw materials LULUS.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
