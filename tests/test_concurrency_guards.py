"""Regression test konkurensi deterministik untuk PR #148 (3 temuan P2 + 1 P3).

  P2-1  hapus varian bahan baku bersamaan -> tak boleh mengosongkan varian
  P2-2  aktivasi vs batalkan undangan      -> akun aktif tak boleh terhapus
  P2-3  hapus/ganti PDF produk bersamaan   -> file/URL baru tak boleh hilang
  P3-1  badge ED cache stampede            -> satu siklus refresh (single-flight)

Deterministik: titik jeda memakai hook/Barrier/Event (bukan sleep untuk
menentukan hasil). Tanpa koneksi jaringan/produksi: Supabase diganti fake
in-memory yang thread-safe. Dijalankan: python tests/test_concurrency_guards.py
"""
import asyncio
import inspect
import io
import os
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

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

import app.env_guard as _eg  # noqa: E402
_eg.find_dotenv_files = lambda: []

from _fakes import CheckRunner, FakeApp, FakeLimiter, make_admin_user  # noqa: E402

_RUNNER = CheckRunner()


def check(name, ok, detail=""):
    return _RUNNER.check(name, ok, detail)


def _call(fn, *args, **kwargs):
    """Panggil handler sync atau async (hasil offload_blocking) dari thread."""
    res = fn(*args, **kwargs)
    if inspect.isawaitable(res):
        res = asyncio.run(res)
    return res


# ---------------------------------------------------------------------------
# Fake Supabase in-memory (thread-safe, tiap statement atomik)
# ---------------------------------------------------------------------------
class MemDB:
    def __init__(self, tables):
        self.tables = {k: [dict(r) for r in v] for k, v in tables.items()}
        self.lock = threading.RLock()
        self.before_select = None       # fn(table, filters) dipanggil sebelum SELECT
        self.after = {}                 # (table, op) -> fn(result_rows) satu kali
        self.rpc_handlers = {}
        self.parent_locks = {}
        self.auth_deleted = []
        self.on_delete_user = None
        self.delete_active = 0
        self.delete_active_max = 0
        self.storage_removed = []
        self.auth = SimpleNamespace(admin=SimpleNamespace(delete_user=self._delete_user))
        self.storage = SimpleNamespace(from_=self._from)
        self._tick = 0

    def _from(self, bucket):
        return SimpleNamespace(remove=lambda paths: self.storage_removed.append((bucket, list(paths))) or [])

    def _delete_user(self, uid):
        with self.lock:
            self.delete_active += 1
            self.delete_active_max = max(self.delete_active_max, self.delete_active)
        try:
            if self.on_delete_user:
                self.on_delete_user(uid)
        finally:
            with self.lock:
                self.delete_active -= 1
        with self.lock:
            self.auth_deleted.append(uid)
            self.tables["profiles"] = [r for r in self.tables.get("profiles", []) if r["id"] != uid]

    def table(self, name):
        return Query(self, name)

    def rpc(self, name, params):
        return SimpleNamespace(execute=lambda: SimpleNamespace(data=self.rpc_handlers[name](params), error=None))

    def parent_lock(self, key):
        with self.lock:
            return self.parent_locks.setdefault(key, threading.Lock())


class Query:
    def __init__(self, db, table):
        self.db, self.t = db, table
        self.op, self.payload, self.filters = "select", None, []
        self._single = False
        self._order = None
        self._limit = None

    def select(self, *a, **k):
        if self.op not in ("update", "delete"):
            self.op = "select"
        return self
    def insert(self, payload): self.op, self.payload = "insert", payload; return self
    def update(self, payload): self.op, self.payload = "update", payload; return self
    def delete(self): self.op = "delete"; return self
    def eq(self, c, v): self.filters.append(("eq", c, v)); return self
    def neq(self, c, v): self.filters.append(("neq", c, v)); return self
    def in_(self, c, v): self.filters.append(("in", c, list(v))); return self
    def is_(self, c, v): self.filters.append(("is", c, v)); return self
    def single(self): self._single = True; return self
    def limit(self, n): self._limit = n; return self
    def order(self, c, **k): self._order = c; return self

    def _match(self, row):
        for kind, c, v in self.filters:
            x = row.get(c)
            if kind == "eq" and x != v: return False
            if kind == "neq" and x == v: return False
            if kind == "in" and x not in v: return False
            if kind == "is" and not (x is None if v in (None, "null") else x == v): return False
        return True

    def execute(self):
        db = self.db
        with db.lock:
            rows = db.tables.setdefault(self.t, [])
            if self.op == "select":
                out = [dict(r) for r in rows if self._match(r)]
                if self._order:
                    out.sort(key=lambda r: r.get(self._order) or 0)
                if self._limit:
                    out = out[: self._limit]
            elif self.op == "update":
                out = []
                for r in rows:
                    if self._match(r):
                        r.update(self.payload)
                        db._tick += 1
                        r["updated_at"] = f"t{db._tick}"
                        out.append(dict(r))
            elif self.op == "delete":
                out = [dict(r) for r in rows if self._match(r)]
                db.tables[self.t] = [r for r in rows if not self._match(r)]
            else:
                out = [dict(self.payload)]
                rows.append(dict(self.payload))
        if self.op == "select" and db.before_select:
            # dipanggil SETELAH baca: kedua thread sudah memegang hitungan basi
            db.before_select(self.t, list(self.filters))
        hook = db.after.pop((self.t, self.op), None)
        if hook:
            hook(out)
        if self._single:
            if not out:
                raise RuntimeError("no rows")
            return SimpleNamespace(data=out[0])
        return SimpleNamespace(data=out)


def _run_threads(fns, timeout=15):
    results = [None] * len(fns)

    def wrap(i, fn):
        try:
            results[i] = fn()
        except BaseException as exc:  # noqa: BLE001
            results[i] = exc
    ths = [threading.Thread(target=wrap, args=(i, f), daemon=True) for i, f in enumerate(fns)]
    for t in ths:
        t.start()
    for t in ths:
        t.join(timeout)
    return results


# ---------------------------------------------------------------------------
# P2-1: hapus varian bersamaan
# ---------------------------------------------------------------------------
def test_p2_1_variant_delete_race():
    import app.raw_materials_routes as rmr
    RM, V1, V2 = "rm-1", "var-1", "var-2"
    db = MemDB({
        "raw_materials": [{"id": RM, "nama_dagang": "Bahan", "perusahaan": "PT Erfi"}],
        "raw_material_composition_variants": [
            {"id": V1, "raw_material_id": RM, "nama_varian": "A", "is_default": True, "created_at": 1},
            {"id": V2, "raw_material_id": RM, "nama_varian": "B", "is_default": False, "created_at": 2},
        ],
        "raw_material_components": [],
        "product_formula_lines": [],
    })

    # Fungsi SQL (migrasi 017) ditiru: kunci baris induk, hitung SETELAH lock.
    def rpc_delete(params):
        rm, vid = params["p_raw_material_id"], params["p_variant_id"]
        with db.parent_lock(rm):
            with db.lock:
                vs = db.tables["raw_material_composition_variants"]
                mine = [v for v in vs if v["raw_material_id"] == rm]
                tgt = next((v for v in mine if v["id"] == vid), None)
                if not tgt:
                    return {"result": "not_found"}
                if len(mine) <= 1:
                    return {"result": "last_variant"}
                db.tables["raw_material_composition_variants"] = [v for v in vs if v["id"] != vid]
                rest = [v for v in db.tables["raw_material_composition_variants"] if v["raw_material_id"] == rm]
                if not any(v["is_default"] for v in rest):
                    sorted(rest, key=lambda v: v["created_at"])[0]["is_default"] = True
                return {"result": "deleted"}
    db.rpc_handlers["delete_raw_material_variant"] = rpc_delete

    # Jalur lama (non-atomik): kedua thread membaca hitungan varian lebih dulu.
    barrier = threading.Barrier(2)

    def before_select(table, filters):
        cols = [c for _, c, _ in filters]
        if table == "raw_material_composition_variants" and cols == ["raw_material_id"]:
            try:
                barrier.wait(timeout=3)
            except threading.BrokenBarrierError:
                pass
    db.before_select = before_select

    app = FakeApp()
    orig = rmr.supabase
    rmr.supabase = db
    try:
        rmr.register_raw_materials_routes(
            app,
            get_current_user=lambda: None,
            log_activity=lambda *a, **k: None,
            templates=SimpleNamespace(TemplateResponse=lambda **k: "ok"),
            compute_status_na=lambda *a, **k: ("Belum", 0),
            _resolve_variant_components=lambda *a, **k: [],
            _ensure_default_variant=lambda *a, **k: V1,
            _flag_bahan_aktif=lambda *a, **k: False,
            _build_diff_changes=lambda *a, **k: [],
            _parse_storage_url=lambda url: (None, None),
            _upload_msds_and_upsert_company_doc=lambda *a, **k: None,
        )
        fn = app.routes[("POST", "/raw-materials/{rm_id}/variants/{variant_id}/delete")]
        admin = make_admin_user()
        req = SimpleNamespace(cookies={}, headers={}, url=SimpleNamespace(path="/x"), client=None)
        res = _run_threads([
            lambda: _call(fn, req, RM, V1, admin),
            lambda: _call(fn, req, RM, V2, admin),
        ])
    finally:
        rmr.supabase = orig
    left = [v for v in db.tables["raw_material_composition_variants"] if v["raw_material_id"] == RM]
    check("P2-1 tidak ada handler yang crash", not any(isinstance(r, BaseException) for r in res), repr(res))
    check("P2-1 minimal 1 varian tersisa setelah dua hapus bersamaan", len(left) == 1, f"sisa={len(left)}")
    check("P2-1 tepat 1 default", sum(1 for v in left if v["is_default"]) == 1,
          f"default={[v['is_default'] for v in left]}")


# ---------------------------------------------------------------------------
# P2-2: aktivasi vs batalkan undangan
# ---------------------------------------------------------------------------
def _activation_claim(db, uid):
    """Klaim atomik aktivasi (activate_routes: UPDATE ... WHERE status='pending')."""
    return db.table("profiles").update({"status": "active"}).eq("id", uid).eq("status", "pending").execute().data


def _cancel_env(db):
    import app.admin_users_routes as aur
    from app.mailer import mask_email
    app = FakeApp()
    logs = []
    aur.register_admin_users_routes(
        app, lambda _r: None, db,
        SimpleNamespace(TemplateResponse=lambda **kw: kw),
        lambda *a, **k: logs.append((a, k)),
        lambda p: {}, mask_email, lambda uid: f"User {uid}",
        lambda uid: ("staff", f"User {uid}"), lambda: 0, None, FakeLimiter(),
    )
    return app.routes[("POST", "/admin/users/cancel-invite")], logs


def _profiles_db(uid):
    return MemDB({"profiles": [{
        "id": uid, "full_name": "calon", "role": "staff", "status": "pending",
        "invited_email": "c@example.com", "is_protected": False, "updated_at": "t0",
    }]})


def test_p2_2_activate_wins_before_cancel_claim():
    uid = "u-1"
    db = _profiles_db(uid)
    admin = make_admin_user()
    fn, _logs = _cancel_env(db)
    # Setelah cancel membaca snapshot (pending), aktivasi menang.
    db.after[("profiles", "select")] = lambda rows: _activation_claim(db, uid)
    _call(fn, SimpleNamespace(), uid, admin)
    prof = [r for r in db.tables["profiles"] if r["id"] == uid]
    check("P2-2 akun yang sudah aktif TIDAK dihapus dari Auth", uid not in db.auth_deleted, f"deleted={db.auth_deleted}")
    check("P2-2 profil aktif tetap ada", bool(prof) and prof[0]["status"] == "active", repr(prof))


def test_p2_2_cancel_claim_blocks_activation():
    uid = "u-2"
    db = _profiles_db(uid)
    admin = make_admin_user()
    fn, _logs = _cancel_env(db)
    outcome = {}
    # Tepat sebelum Auth dihapus, aktivasi mencoba mengklaim.
    db.on_delete_user = lambda u: outcome.__setitem__("claim", _activation_claim(db, uid))
    _call(fn, SimpleNamespace(), uid, admin)
    check("P2-2 klaim aktivasi gagal saat pembatalan memegang klaim", outcome.get("claim") == [], repr(outcome))
    check("P2-2 pembatalan tuntas (Auth dihapus)", uid in db.auth_deleted)


def test_p3_1_duplicate_cancel_cannot_take_over_claim():
    uid = "u-dupe"
    db = _profiles_db(uid)
    admin = make_admin_user()
    fn, _logs = _cancel_env(db)
    entered = threading.Event()
    release = threading.Event()

    def hold_delete(_uid):
        entered.set()
        release.wait(5)

    db.on_delete_user = hold_delete
    first = threading.Thread(target=lambda: _call(fn, SimpleNamespace(), uid, admin), daemon=True)
    first.start()
    assert entered.wait(5), "request pertama belum memulai delete Auth"
    second = _call(fn, SimpleNamespace(), uid, admin)
    release.set()
    first.join(5)
    check("P3-1 request cancelling kedua tidak mengambil alih klaim",
          "status=cancel_in_progress" in second.headers["location"], second.headers)
    check("P3-1 hanya satu operasi Auth aktif per akun",
          db.delete_active_max == 1 and db.auth_deleted.count(uid) == 1,
          f"max_active={db.delete_active_max}, deleted={db.auth_deleted}")


# ---------------------------------------------------------------------------
# P2-3: hapus file vs unggah file baru
# ---------------------------------------------------------------------------
def test_p2_3_delete_file_does_not_clobber_new_upload():
    from app.products_routes import register_products_routes
    PID = "prod-1"
    base = "https://ci.invalid.supabase.co/storage/v1/object/public/raw-material-docs/"
    old_url = base + f"products/{PID}/analisa_produk_jadi.pdf"
    new_url = base + f"products/{PID}/analisa_produk_jadi_" + "a" * 32 + ".pdf"
    db = MemDB({"products": [{
        "id": PID, "nama_produk": "P", "perusahaan": "PT Erfi", "is_deleted": False,
        "analisa_produk_jadi_file_url": old_url,
    }]})
    app = FakeApp()
    from fastapi.templating import Jinja2Templates
    register_products_routes(
        app, get_current_user=lambda: None, supabase=db,
        templates=Jinja2Templates(directory=str(ROOT / "app" / "templates")),
        log_activity=lambda *a, **k: None, compute_status_na=lambda *a, **k: {},
        get_company_info=lambda p: {"nama": p}, format_date_id=lambda d: str(d or ""),
        get_ed_notification_count=lambda: 0,
        COMPANY_INFO={"PT Erfi": {"nama": "PT Erfi"}}, slugify=lambda v: str(v),
        _resolve_variant_components=lambda *a, **k: [], _flag_bahan_aktif=lambda *a, **k: False,
        _build_diff_changes=lambda *a, **k: [], _logo_render_width=lambda *a, **k: 100,
        _pdf_link_callback=lambda u, r: u,
    )
    fn = app.routes[("POST", "/products/{product_id}/delete-file")]

    # Setelah delete membaca produk, proses lain mengganti file (URL baru).
    def concurrent_upload(_rows):
        with db.lock:
            db.tables["products"][0]["analisa_produk_jadi_file_url"] = new_url
    db.after[("products", "select")] = concurrent_upload
    req = SimpleNamespace(cookies={}, headers={}, url=SimpleNamespace(path="/x"), client=None)
    _call(fn, req, PID, "analisa_produk_jadi_file", make_admin_user())
    cur = db.tables["products"][0]["analisa_produk_jadi_file_url"]
    check("P2-3 URL file baru tidak dikosongkan oleh hapus lama", cur == new_url, repr(cur))
    removed = [p for _, ps in db.storage_removed for p in ps]
    check("P2-3 tidak ada objek yang dihapus saat DB sudah menunjuk file lain", removed == [], repr(removed))


def test_p2_3_conditional_update_single_winner():
    from app import product_files
    PID = "prod-2"
    db = MemDB({"products": [{"id": PID, "is_deleted": False, "analisa_produk_jadi_file_url": "u-old"}]})
    barrier = threading.Barrier(2)

    def contender(new):
        barrier.wait(timeout=5)
        return product_files.conditional_file_update(
            db, PID, {"analisa_produk_jadi_file_url": new}, {"analisa_produk_jadi_file_url": "u-old"})
    res = _run_threads([lambda: contender("u-A"), lambda: contender("u-B")])
    check("P2-3 update bersyarat: tepat satu pemenang", sorted(map(bool, res)) == [False, True], repr(res))
    pid_paths = {product_files.versioned_path(PID, "x") for _ in range(50)}
    check("P2-3 path versi unik per unggahan", len(pid_paths) == 50)
    check("P2-3 path versi di bawah products/{id}/", all(p.startswith(f"products/{PID}/") for p in pid_paths))


def test_p2_1_product_conflict_stops_text_and_formula_save():
    import app.products_routes as pr
    from fastapi.templating import Jinja2Templates

    pid = "product-cas"
    old_url = "https://ci.invalid.supabase.co/storage/v1/object/public/raw-material-docs/products/product-cas/old.pdf"
    db = MemDB({"products": [{
        "id": pid, "nama_produk": "Sebelum", "perusahaan": "PT Erfi",
        "is_deleted": False, "updated_at": "t0", "analisa_produk_jadi_file_url": old_url,
    }]})
    formula_calls = []
    db.rpc_handlers["replace_product_formula"] = lambda params: formula_calls.append(params) or []
    def concurrent_edit(_rows):
        with db.lock:
            db.tables["products"][0].update({"nama_produk": "Perubahan lain", "updated_at": "t1"})
    db.after[("products", "select")] = concurrent_edit
    app = FakeApp()
    pr.register_products_routes(
        app, get_current_user=lambda: None, supabase=db,
        templates=Jinja2Templates(directory=str(ROOT / "app" / "templates")),
        log_activity=lambda *a, **k: None, compute_status_na=lambda *a, **k: {},
        get_company_info=lambda p: {"nama": p}, format_date_id=lambda d: str(d or ""),
        get_ed_notification_count=lambda: 0,
        COMPANY_INFO={"PT Erfi": {"nama": "PT Erfi"}}, slugify=lambda v: str(v),
        _resolve_variant_components=lambda *a, **k: [], _flag_bahan_aktif=lambda *a, **k: False,
        _build_diff_changes=lambda *a, **k: [], _logo_render_width=lambda *a, **k: 100,
        _pdf_link_callback=lambda u, r: u,
    )
    fn = app.routes[("POST", "/products/{product_id}/edit")]
    class Upload:
        filename = "replacement.pdf"
        def __init__(self): self.file = io.BytesIO(b"%PDF-1.4\nvalid")
        async def read(self, limit=-1): return self.file.read(limit)
        async def seek(self, pos): return self.file.seek(pos)
    orig_upload, orig_url, orig_clean = pr.object_store.upload_pdf, pr.object_store.public_url, pr.product_files.remove_unreferenced_object
    cleaned = []
    pr.object_store.upload_pdf = lambda *a, **k: None
    pr.object_store.public_url = lambda bucket, path, **k: f"https://example.test/{path}"
    pr.product_files.remove_unreferenced_object = lambda *a: cleaned.append(a[2:]) or True
    try:
        kwargs = {
            "request": SimpleNamespace(cookies={}, headers={}, url=SimpleNamespace(path="/"), client=None),
            "product_id": pid, "nama_produk": "Request name", "perusahaan": "PT Erfi",
            "nama_customer": None, "sediaan": None, "warna": None, "netto": None,
            "kemasan": None, "no_na_produk": None, "status_na": "aktif",
            "tanggal_aktif_na": None, "acc_sampel": None, "tanggal_text_design": None,
            "teks_marketing": None, "cara_pakai": None, "peringatan": None,
            "penyimpanan": None, "status_progress": "R&D / Sample Phase", "brand_id": None,
            "no_notifikasi_file": None, "cara_pembuatan_file": None,
            "sistem_penomoran_batch_file": None, "analisa_produk_jadi_file": Upload(),
            "spek_produk_jadi_file": None, "spek_pengemas_file": None,
            "laporan_uji_sig_file": None, "protokol_stabilitas_file": None,
            "hasil_stabilitas_file": None, "laporan_keamanan_file": None,
            "monitoring_efek_samping_file": None, "data_klaim_file": None,
            "desain_primer_file": None, "desain_sekunder_file": None,
            "formula_submitted": "1", "raw_material_id": ["rm-1"],
            "percentage": ["100"], "variant_id": [""], "current_user": make_admin_user(),
        }
        response = asyncio.run(fn(**kwargs))
    finally:
        pr.object_store.upload_pdf, pr.object_store.public_url = orig_upload, orig_url
        pr.product_files.remove_unreferenced_object = orig_clean
    check("P2-1 conflict CAS tidak menimpa field produk concurrent", db.tables["products"][0]["nama_produk"] == "Perubahan lain")
    check("P2-1 conflict CAS menghentikan RPC formula", formula_calls == [], repr(formula_calls))
    check("P2-1 objek baru hanya dibersihkan lewat pemeriksaan referensi", len(cleaned) == 1, repr(cleaned))
    check("P2-1 pengguna menerima hasil conflict, bukan sukses", "error_msg" in response.headers.get("set-cookie", ""))


def test_p3_2_validate_all_pdfs_before_any_upload_on_413():
    from app.products_routes import _read_validated_pdf_uploads
    from app.file_validation import MAX_PDF_SIZE
    class Upload:
        def __init__(self, name, data): self.filename, self.file = name, io.BytesIO(data)
        async def read(self, limit=-1): return self.file.read(limit)
        async def seek(self, pos): return self.file.seek(pos)
    uploads = {
        "first": Upload("valid.pdf", b"%PDF-1.4\nvalid"),
        "last": Upload("oversize.pdf", b"%PDF-1.4\n" + b"x" * (MAX_PDF_SIZE + 1)),
    }
    validated, failure = asyncio.run(_read_validated_pdf_uploads(uploads))
    check("P3-2 seluruh file dibaca dan validasi size menghasilkan HTTP 413",
          failure is not None and failure[0] == 413 and validated == {}, repr(failure))
    check("P3-2 valid PDF rewind setelah melewati validasi awal",
          uploads["first"].file.tell() == 0)


def test_p3_1_cancel_claim_timestamp_offsets_compare_as_same_instant():
    from app.admin_users_routes import _same_instant
    check("P3-1 timestamp WIB dan UTC mewakili instant sama",
          _same_instant("2026-12-22T12:00:00+07:00", "2026-12-22T05:00:00Z"))
    check("P3-1 timestamp berbeda tetap dianggap klaim berbeda",
          not _same_instant("2026-12-22T12:00:00+07:00", "2026-12-22T05:00:01Z"))


def test_p3_2_update_handler_does_not_upload_before_all_files_validate():
    import app.products_routes as pr
    pid = "product-validate-all"
    db = MemDB({"products": [{
        "id": pid, "nama_produk": "Before", "perusahaan": "PT Erfi", "is_deleted": False,
        "updated_at": "t0", "analisa_produk_jadi_file_url": None,
    }]})
    app = FakeApp()
    pr.register_products_routes(
        app, get_current_user=lambda: None, supabase=db,
        templates=SimpleNamespace(TemplateResponse=lambda **kw: kw),
        log_activity=lambda *a, **k: None, compute_status_na=lambda *a, **k: {},
        get_company_info=lambda p: {}, format_date_id=lambda d: str(d or ""),
        get_ed_notification_count=lambda: 0, COMPANY_INFO={}, slugify=lambda v: str(v),
        _resolve_variant_components=lambda *a, **k: [], _flag_bahan_aktif=lambda *a, **k: False,
        _build_diff_changes=lambda *a, **k: [], _logo_render_width=lambda *a, **k: 100,
        _pdf_link_callback=lambda u, r: u,
    )
    class Upload:
        def __init__(self, name, data): self.filename, self.file = name, io.BytesIO(data)
        async def read(self, limit=-1): return self.file.read(limit)
        async def seek(self, pos): return self.file.seek(pos)
    uploaded, cleaned = [], []
    fail_upload_at = {"index": None}
    orig_upload, orig_url = pr.object_store.upload_pdf, pr.object_store.public_url
    orig_clean, orig_cas = pr.product_files.remove_unreferenced_object, pr.product_files.conditional_file_update
    def storage_upload(*a, **k):
        uploaded.append(a)
        if fail_upload_at["index"] == len(uploaded):
            raise RuntimeError("injected storage failure")
    pr.object_store.upload_pdf = storage_upload
    pr.object_store.public_url = lambda bucket, path, **k: f"https://example.test/{path}"
    pr.product_files.remove_unreferenced_object = lambda *a: cleaned.append(a[2:]) or True
    good, bad = Upload("good.pdf", b"%PDF-1.4\nvalid"), Upload("bad.pdf", b"not a pdf")
    kwargs = {
        "request": SimpleNamespace(cookies={}, headers={}, url=SimpleNamespace(path="/"), client=None),
        "product_id": pid, "nama_produk": "Requested", "perusahaan": "PT Erfi",
        "nama_customer": None, "sediaan": None, "warna": None, "netto": None, "kemasan": None,
        "no_na_produk": None, "status_na": "aktif", "tanggal_aktif_na": None, "acc_sampel": None,
        "tanggal_text_design": None, "teks_marketing": None, "cara_pakai": None, "peringatan": None,
        "penyimpanan": None, "status_progress": "R&D / Sample Phase", "brand_id": None,
        "no_notifikasi_file": None, "cara_pembuatan_file": None, "sistem_penomoran_batch_file": None,
        "analisa_produk_jadi_file": good, "spek_produk_jadi_file": None, "spek_pengemas_file": None,
        "laporan_uji_sig_file": None, "protokol_stabilitas_file": None, "hasil_stabilitas_file": None,
        "laporan_keamanan_file": None, "monitoring_efek_samping_file": None, "data_klaim_file": bad,
        "desain_primer_file": None, "desain_sekunder_file": None,
        "formula_submitted": None, "raw_material_id": [], "percentage": [], "variant_id": [],
        "current_user": make_admin_user(),
    }
    try:
        response = asyncio.run(app.routes[("POST", "/products/{product_id}/edit")](**kwargs))
        check("P3-2 invalid second PDF causes zero actual storage calls", uploaded == [])
        check("P3-2 invalid second PDF leaves product unchanged",
              db.tables["products"][0]["nama_produk"] == "Before")

        uploaded.clear()
        from app.file_validation import MAX_PDF_SIZE
        kwargs["data_klaim_file"] = Upload("oversize.pdf", b"%PDF-1.4\n" + b"x" * (MAX_PDF_SIZE + 1))
        from fastapi import HTTPException
        try:
            asyncio.run(app.routes[("POST", "/products/{product_id}/edit")](**kwargs))
            oversize_code = None
        except HTTPException as exc:
            oversize_code = exc.status_code
        check("P3-2 valid first plus oversize second returns 413 before storage",
              oversize_code == 413 and uploaded == [])

        uploaded.clear()
        fail_upload_at["index"] = 2
        kwargs["analisa_produk_jadi_file"] = Upload("first.pdf", b"%PDF-1.4\nfirst")
        kwargs["data_klaim_file"] = Upload("second.pdf", b"%PDF-1.4\nsecond")
        response = asyncio.run(app.routes[("POST", "/products/{product_id}/edit")](**kwargs))
        check("P3-4 failing second storage upload is reached after first", len(uploaded) == 2)
        check("P3-4 failed multi-upload cleans tracked new objects safely", len(cleaned) == 2, repr(cleaned))
        check("P3-4 failed multi-upload does not write product DB", db.tables["products"][0]["nama_produk"] == "Before")

        uploaded.clear()
        cleaned.clear()
        fail_upload_at["index"] = None
        def ambiguous_cas(*_a, **_k): raise TimeoutError("database outcome unknown")
        pr.product_files.conditional_file_update = ambiguous_cas
        response = asyncio.run(app.routes[("POST", "/products/{product_id}/edit")](**kwargs))
        check("P3-4 ambiguous DB result preserves newly uploaded objects", len(uploaded) == 2 and cleaned == [])
        check("P3-4 ambiguous DB result returns non-success response", "error_msg" in response.headers.get("set-cookie", ""))
    finally:
        pr.object_store.upload_pdf, pr.object_store.public_url = orig_upload, orig_url
        pr.product_files.remove_unreferenced_object, pr.product_files.conditional_file_update = orig_clean, orig_cas
    check("P3-4 ambiguous DB response has route redirect status", response.status_code == 303)


def test_p3_logging_audit_paths_offload_success_and_formula_failure():
    import app.products_routes as pr
    pid = "product-audit-offload"
    main_thread = threading.get_ident()
    observed = []
    entered, release, fallback_release = threading.Event(), threading.Event(), threading.Event()
    state = {"block": False}

    def audit(*args, **kwargs):
        observed.append((threading.get_ident(), kwargs.get("outcome")))
        if state["block"]:
            entered.set()
            release.wait(2)

    db = MemDB({"products": [{
        "id": pid, "nama_produk": "Audit test", "perusahaan": "PT Erfi",
        "is_deleted": False, "updated_at": "t0",
    }]})
    app = FakeApp()
    pr.register_products_routes(
        app, get_current_user=lambda: None, supabase=db,
        templates=SimpleNamespace(TemplateResponse=lambda **kw: kw),
        log_activity=audit, compute_status_na=lambda *a, **k: {},
        get_company_info=lambda p: {}, format_date_id=lambda d: str(d or ""),
        get_ed_notification_count=lambda: 0, COMPANY_INFO={}, slugify=lambda v: str(v),
        _resolve_variant_components=lambda *a, **k: [], _flag_bahan_aktif=lambda *a, **k: False,
        _build_diff_changes=lambda *a, **k: [], _logo_render_width=lambda *a, **k: 100,
        _pdf_link_callback=lambda u, r: u,
    )
    fn = app.routes[("POST", "/products/{product_id}/edit")]
    kwargs = {
        "request": SimpleNamespace(cookies={}, headers={}, url=SimpleNamespace(path="/"), client=None),
        "product_id": pid, "nama_produk": "Audit test", "perusahaan": "PT Erfi",
        "nama_customer": None, "sediaan": None, "warna": None, "netto": None, "kemasan": None,
        "no_na_produk": None, "status_na": "aktif", "tanggal_aktif_na": None, "acc_sampel": None,
        "tanggal_text_design": None, "teks_marketing": None, "cara_pakai": None, "peringatan": None,
        "penyimpanan": None, "status_progress": "R&D / Sample Phase", "brand_id": None,
        "no_notifikasi_file": None, "cara_pembuatan_file": None, "sistem_penomoran_batch_file": None,
        "analisa_produk_jadi_file": None, "spek_produk_jadi_file": None, "spek_pengemas_file": None,
        "laporan_uji_sig_file": None, "protokol_stabilitas_file": None, "hasil_stabilitas_file": None,
        "laporan_keamanan_file": None, "monitoring_efek_samping_file": None, "data_klaim_file": None,
        "desain_primer_file": None, "desain_sekunder_file": None,
        "formula_submitted": "1", "raw_material_id": ["rm-audit"],
        "percentage": ["100"], "variant_id": [""], "current_user": make_admin_user(),
    }

    async def run_case(formula_fails):
        entered.clear(); release.clear(); fallback_release.clear()
        state["block"] = True
        if formula_fails:
            db.rpc_handlers["replace_product_formula"] = lambda _p: (_ for _ in ()).throw(RuntimeError("injected RPC failure"))
        else:
            db.rpc_handlers["replace_product_formula"] = lambda _p: 1
        def fallback():
            if entered.wait(1) and not release.wait(0.2):
                fallback_release.set()
                release.set()
        threading.Thread(target=fallback, daemon=True).start()

        async def pulse_until_audit():
            await asyncio.to_thread(entered.wait, 1)
            await asyncio.sleep(0)
            release.set()

        response, _ = await asyncio.gather(fn(**kwargs), pulse_until_audit())
        state["block"] = False
        return response

    success_response = asyncio.run(run_case(False))
    success_thread, success_outcome = observed[-1]
    failed_response = asyncio.run(run_case(True))
    failed_thread, failed_outcome = observed[-1]
    check("P3 audit success runs on worker and event loop advances",
          success_thread != main_thread and not fallback_release.is_set()
          and success_outcome is None and success_response.status_code == 303)
    check("P3 formula-failure audit runs on worker and event loop advances",
          failed_thread != main_thread and not fallback_release.is_set()
          and failed_outcome == "failed" and failed_response.status_code == 303)


def test_upload_cli_staging_bootstrap():
    """Run the real CLI in an isolated repo with synthetic settings and no network."""
    import shutil
    import subprocess
    import tempfile

    from app.staging_preflight import STAGING_HOST

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "tests").mkdir()
        (root / "app").mkdir()
        (root / "app/__init__.py").touch()
        for path in ("tests/e2e_upload_staging.py", "app/config.py",
                     "app/object_store.py", "app/staging_preflight.py"):
            shutil.copyfile(ROOT / path, root / path)
        (root / ".env.staging").write_text(
            f"DIP_APP_ENV=staging\nSUPABASE_URL=https://{STAGING_HOST}\n"
            "SUPABASE_KEY=dummy\nSUPABASE_SERVICE_ROLE_KEY=dummy\n"
            "STORAGE_BACKEND=r2\nR2_BUCKET_SUFFIX=-stg\nR2_ACCOUNT_ID=dummy\n"
            "R2_ACCESS_KEY_ID=dummy\nR2_SECRET_ACCESS_KEY=dummy\n"
            'R2_PUBLIC_BASES={"legal-documents-stg":"https://cdn.invalid"}\n',
            encoding="utf-8",
        )
        (root / "staging.log").write_text("STAGING PREFLIGHT PASS", encoding="utf-8")
        (root / "supabase.py").write_text(
            """import os

class FakeDB:
    def chain(self, *args):
        return self
    table = select = eq = limit = execute = chain
    data = [{"id": "fixture", "file_url": os.environ["TEST_NIB_URL"]}]

    @property
    def storage(self):
        raise SystemExit("fixture: snapshot reached")

def create_client(*args):
    return FakeDB()
""", encoding="utf-8",
        )
        env = {k: os.environ[k] for k in ("PATH", "SYSTEMROOT", "TEMP", "TMP") if k in os.environ}
        env.update(STAGING_ADMIN_EMAIL="test@example.invalid", STAGING_ADMIN_PASSWORD="dummy",
                   TEST_NIB_URL="https://cdn.invalid/company-docs/nib_erfi.pdf")

        def run_cli(**overrides):
            return subprocess.run(
                [sys.executable, "-I", "tests/e2e_upload_staging.py", "--log", "staging.log"],
                cwd=root, env={**env, **overrides}, capture_output=True,
                text=True, encoding="utf-8", errors="replace", timeout=30,
            )

        ok = run_cli()
        check("CLI loads staging R2 URL without PYTHONPATH",
              ok.returncode == 1 and ok.stderr.strip().endswith("fixture: snapshot reached")
              and "[PASS] preflight URL NIB" in ok.stdout)
        mismatch = run_cli(TEST_NIB_URL="https://old.invalid/nib.pdf")
        check("CLI rejects stale URL before snapshot",
              mismatch.returncode == 1 and "[ABORT] preflight URL NIB" in mismatch.stderr)
        conflict = run_cli(STORAGE_BACKEND="supabase")
        check("CLI rejects inherited storage settings",
              conflict.returncode == 1 and "[ABORT] [upload-shell]" in conflict.stderr)


def test_p3_staging_log_capture_and_conditional_nib_restore():
    import logging
    from scripts.run_staging_8017 import configure_staging_logging
    from app import object_store
    import e2e_upload_staging as upload_e2e

    prior_public_url = object_store.public_url
    canonical_nib_url = "https://r2-staging.example/legal-documents/company-docs/nib_erfi.pdf"
    public_url_calls = []
    object_store.public_url = lambda bucket, path, client=None: (
        public_url_calls.append((bucket, path, client)) or canonical_nib_url
    )
    try:
        fake_db_for_preflight = object()
        matches, detail = upload_e2e.preflight_nib_backend_url(canonical_nib_url, fake_db_for_preflight)
        check("P3 NIB URL kanonis aktif lolos preflight read-only",
              matches and "cocok" in detail and public_url_calls == [
                  (upload_e2e.BUCKET_LOGICAL, upload_e2e.KEY, fake_db_for_preflight)
              ])
        public_url_calls.clear()
        matches, detail = upload_e2e.preflight_nib_backend_url(
            "https://project.supabase.co/storage/v1/object/public/legal-documents/company-docs/nib_erfi.pdf",
            fake_db_for_preflight,
        )
        check("P3 NIB URL mismatch aborts preflight sebelum mutasi",
              not matches and "dibatalkan sebelum perubahan" in detail
              and len(public_url_calls) == 1)
    finally:
        object_store.public_url = prior_public_url

    root = logging.getLogger()
    old_handlers, old_level = root.handlers[:], root.level
    capture = io.StringIO()
    try:
        configure_staging_logging(capture)
        object_store._log_r2_ok("upload", "legal-documents", "legal-documents-stg", "company-docs/nib_erfi.pdf")
        object_store._log_storage_repair("upload", "legal-documents", "company-docs/nib_erfi.pdf", "r2", "injected")
        lines = capture.getvalue().splitlines()
        check("P3 launcher stdout captures storage_r2_ok and storage_repair",
              len(lines) == 2 and all("company-docs/nib_erfi.pdf" in line for line in lines))
    finally:
        root.handlers[:] = old_handlers
        root.setLevel(old_level)

    conditional_calls = []
    fake_bucket = SimpleNamespace(update=lambda path, data, opts: conditional_calls.append(("supabase", path, opts)))
    fake_db = SimpleNamespace(storage=SimpleNamespace(from_=lambda _bucket: fake_bucket))
    class FakeR2:
        def put_object(self, **kwargs): conditional_calls.append(("r2", kwargs))
    orig_r2_client = upload_e2e.r2_client
    upload_e2e.r2_client = lambda _cfg: FakeR2()
    try:
        cfg = {"R2_BUCKET_SUFFIX": "-stg"}
        upload_e2e._conditional_restore_object("supabase", fake_db, cfg, b"prior", '"etag-1"')
        upload_e2e._conditional_restore_object("r2", fake_db, cfg, b"prior", '"etag-2"')
    finally:
        upload_e2e.r2_client = orig_r2_client
    check("P3 NIB restores send provider-specific If-Match ETags",
          conditional_calls[0][2]["headers"]["If-Match"] == '"etag-1"'
          and conditional_calls[1][1]["IfMatch"] == '"etag-2"')

    backup = {"supabase": b"old-supabase", "r2": b"old-r2"}
    marker = b"test-upload"
    row0 = {"id": "nib-row", "perusahaan": "PT Erfi", "file_url": "staging/nib.pdf"}

    def fixture(current, row=None, mutate_on_second_read=None):
        state = {"objects": dict(current), "row": dict(row or row0), "calls": [], "reads": 0}
        def read_row(): return dict(state["row"])
        def read_objects():
            state["reads"] += 1
            if mutate_on_second_read and state["reads"] == 2:
                mutate_on_second_read(state)
            return {k: (v[0], v[1]) for k, v in state["objects"].items()}
        def restore(provider, data, etag):
            state["calls"].append((provider, etag))
            current_body, current_etag = state["objects"][provider]
            if current_etag != etag:
                return False
            state["objects"][provider] = (data, f"restored-{provider}")
            return True
        return state, read_row, read_objects, restore

    state, read_row, read_objects, restore = fixture({
        "supabase": (backup["supabase"], "s-old"), "r2": (backup["r2"], "r-old"),
    })
    result, calls = upload_e2e.restore_nib_if_owned(
        upload_attempted=False, expected_row=row0, uploaded=marker, prior=backup,
        read_row=read_row, read_objects=read_objects, restore_object=restore,
    )
    check("P3 NIB tidak di-restore bila upload belum dimulai dan bytes masih utuh",
          result == "not_started_unchanged" and not state["calls"])

    state, read_row, read_objects, restore = fixture({
        "supabase": (backup["supabase"], "s-old"), "r2": (marker, "r-test"),
    })
    result, providers = upload_e2e.restore_nib_if_owned(
        upload_attempted=True, expected_row=row0, uploaded=marker, prior=backup,
        read_row=read_row, read_objects=read_objects, restore_object=restore,
    )
    check("P3 NIB partial R2 upload restores only owned changed provider",
          result == "restored" and providers == ["r2"] and state["objects"]["r2"][0] == backup["r2"])

    state, read_row, read_objects, restore = fixture({
        "supabase": (marker, "s-test"), "r2": (marker, "r-test"),
    })
    result, providers = upload_e2e.restore_nib_if_owned(
        upload_attempted=True, expected_row=row0, uploaded=marker, prior=backup,
        read_row=read_row, read_objects=read_objects, restore_object=restore,
    )
    check("P3 NIB normal restore verifies both providers", result == "restored" and set(providers) == {"supabase", "r2"})

    state, read_row, read_objects, restore = fixture({
        "supabase": (marker, "s-test"), "r2": (marker, "r-test"),
    }, row={**row0, "file_url": "other-user-change.pdf"})
    result, _ = upload_e2e.restore_nib_if_owned(
        upload_attempted=True, expected_row=row0, uploaded=marker, prior=backup,
        read_row=read_row, read_objects=read_objects, restore_object=restore,
    )
    check("P3 NIB concurrent database update blocks restore", result == "database_changed" and state["calls"] == [])

    def concurrent_object_update(state):
        state["objects"]["r2"] = (b"other-user-pdf", "r-other")
    state, read_row, read_objects, restore = fixture({
        "supabase": (marker, "s-test"), "r2": (marker, "r-test"),
    }, mutate_on_second_read=concurrent_object_update)
    result, _ = upload_e2e.restore_nib_if_owned(
        upload_attempted=True, expected_row=row0, uploaded=marker, prior=backup,
        read_row=read_row, read_objects=read_objects, restore_object=restore,
    )
    check("P3 NIB concurrent object update fails conditional restore safely",
          result == "object_changed_during_restore_r2" and state["objects"]["r2"][0] == b"other-user-pdf")


def test_p2_3_remove_replaced_never_touches_foreign_or_kept():
    from app import product_files
    PID = "prod-3"
    db = MemDB({})
    base = "https://ci.invalid.supabase.co/storage/v1/object/public/raw-material-docs/"
    keep = f"products/{PID}/new.pdf"
    product_files.remove_replaced_object(db, PID, base + keep, keep_path=keep)
    product_files.remove_replaced_object(db, PID, base + "products/other-prod/x.pdf")
    check("P2-3 objek yang dipertahankan / milik produk lain tidak dihapus", db.storage_removed == [],
          repr(db.storage_removed))
    product_files.remove_replaced_object(db, PID, base + f"products/{PID}/old.pdf", keep_path=keep)
    check("P2-3 objek lama milik produk dihapus", db.storage_removed == [("raw-material-docs", [f"products/{PID}/old.pdf"])],
          repr(db.storage_removed))


# ---------------------------------------------------------------------------
# P3-1: ED badge single-flight
# ---------------------------------------------------------------------------
class _Chain:
    def __init__(self, counter):
        self._c = counter

    def __getattr__(self, name):
        if name == "execute":
            return self._exec
        return lambda *a, **k: self

    def _exec(self):
        self._c.hit()
        return SimpleNamespace(data=[])


class _CountingSupabase:
    def __init__(self, fail=False):
        self.lock = threading.Lock()
        self.executes = 0
        self.started = threading.Event()
        self.release = threading.Event()
        self.fail = fail

    def hit(self):
        with self.lock:
            self.executes += 1
        self.started.set()
        self.release.wait(10)
        if self.fail:
            raise RuntimeError("db down")

    def table(self, name):
        return _Chain(self)


def _ed_stampede(fail):
    import app.main as m
    sb = _CountingSupabase(fail=fail)
    orig = m.supabase
    m.supabase = sb
    m._ED_BADGE_CACHE["ts"] = 0.0
    m._ED_BADGE_CACHE["count"] = 0
    try:
        async def scenario():
            tasks = [asyncio.ensure_future(_await(m.get_ed_notification_count())) for _ in range(8)]
            await asyncio.get_running_loop().run_in_executor(None, sb.started.wait, 10)
            # event loop tetap responsif selagi refresh tertahan
            t0 = time.monotonic()
            await asyncio.sleep(0.3)
            responsive = time.monotonic() - t0 < 1.0
            sb.release.set()
            return await asyncio.gather(*tasks), responsive
        res, responsive = asyncio.run(scenario())
    finally:
        m.supabase = orig
    return m, sb, res, responsive


async def _await(x):
    return (await x) if inspect.isawaitable(x) else x


def test_p3_1_ed_badge_single_flight_success():
    m, sb, res, responsive = _ed_stampede(fail=False)
    # Satu siklus refresh = 1 execute batch + 1 execute produk.
    check("P3-1 request bersamaan hanya 1 siklus refresh (success)", sb.executes == 2, f"executes={sb.executes}")
    check("P3-1 semua pemanggil dapat hasil sama", len(set(res)) == 1, repr(res))
    check("P3-1 event loop tetap responsif", responsive)
    # TTL 60 detik tetap berlaku
    m._ED_BADGE_CACHE["ts"] = time.monotonic() - 61
    sb.executes = 0
    sb.release.set()
    orig = m.supabase
    m.supabase = sb
    try:
        asyncio.run(_await(m.get_ed_notification_count()))
    finally:
        m.supabase = orig
    check("P3-1 cache kedaluwarsa (>60 dtk) memicu refresh baru", sb.executes >= 1, f"executes={sb.executes}")


def test_p3_1_ed_badge_single_flight_failure():
    import io
    from contextlib import redirect_stdout
    with redirect_stdout(io.StringIO()):
        m, sb, res, _ = _ed_stampede(fail=True)
    check("P3-1 kegagalan refresh dibagi ke pengikut (tanpa query ulang)", sb.executes == 1, f"executes={sb.executes}")
    check("P3-1 hasil gagal = 0 dan tidak di-cache", set(res) == {0} and not m._ED_BADGE_CACHE["ts"], repr(res))


def test_p2_formula_rpc_rejects_soft_deleted_product_before_formula_delete():
    import app.products_routes as pr

    migration_path = ROOT / "migration" / "020_guard_deleted_product_formula.sql"
    sql = migration_path.read_text(encoding="utf-8") if migration_path.exists() else ""
    lower = sql.lower()
    lock_pos = lower.find("for update")
    predicate_pos = lower.find("p.is_deleted = false")
    delete_pos = lower.find("delete from public.product_formula_lines")
    check("P2 formula RPC 020 keeps existing signature via CREATE OR REPLACE",
          "create or replace function public.replace_product_formula(" in lower
          and "p_product_id uuid" in lower and "p_lines jsonb" in lower
          and "returns integer" in lower)
    check("P2 formula RPC checks is_deleted=false in locked product SELECT",
          predicate_pos >= 0 and lock_pos > predicate_pos,
          f"predicate={predicate_pos}, lock={lock_pos}")
    check("P2 formula RPC rejects deleted product before formula DELETE",
          lock_pos >= 0 and delete_pos > lock_pos
          and "using errcode = 'p0002'" in lower)

    deleted = RuntimeError("database detail is not user-safe")
    deleted.code = "P0002"
    deleted.message = "Formula Bab 2: produk sudah di Sampah, formula tidak disimpan."
    kind = pr._classify_formula_rpc_error(deleted)
    user_message, audit_note = pr._formula_failure_message(kind, deleted)
    check("P2 deleted-product RPC error gets a distinct conflict classification", kind == "deleted")
    check("P2 user message says old formula remains and product needs restore",
          "Formula lama tetap utuh" in user_message and "pulihkan produk" in user_message)
    check("P2 audit note is failed/deleted accurate, no success wording",
          "soft-delete" in audit_note and "tidak ada audit sukses" in audit_note)


def main() -> int:
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
            except Exception as exc:  # noqa: BLE001
                check(f"{name} tidak melempar", False, f"{type(exc).__name__}: {exc}")
    if _RUNNER.failures:
        print(f"GAGAL: {len(_RUNNER.failures)} pemeriksaan")
        return 1
    print("OK: semua pemeriksaan konkurensi PR #148 lolos")
    return 0


if __name__ == "__main__":
    sys.exit(main())
