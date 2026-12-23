"""Focused staging E2E for PR #148 P2 invite and formula guards.

Run only with the guarded local staging launcher and STAGING_ADMIN_* env vars.
All fixtures are synthetic and removed in finally.
"""
from __future__ import annotations

import os
import sys
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from http.cookies import SimpleCookie
from pathlib import Path
from urllib.parse import unquote

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))


def main() -> int:
    base_url = os.getenv("STAGING_BASE_URL", "http://127.0.0.1:8017").rstrip("/")
    email = os.getenv("STAGING_ADMIN_EMAIL", "").strip()
    password = os.getenv("STAGING_ADMIN_PASSWORD", "")
    if not email or not password:
        print("[ABORT] staging admin env is required")
        return 2

    import e2e_smoke_refactor as smoke

    cfg = smoke.load_and_guard(base_url)
    os.environ["DIP_APP_ENV"] = "staging"
    os.environ.update(cfg)
    from supabase import create_client
    from playwright.sync_api import sync_playwright
    import httpx

    db = create_client(cfg["SUPABASE_URL"], cfg["SUPABASE_SERVICE_ROLE_KEY"])
    run_id = uuid.uuid4().hex[:12]
    created_users: list[str] = []
    product_id = str(uuid.uuid4())
    raw_material_id = str(uuid.uuid4())
    competing_raw_material_id = str(uuid.uuid4())
    marker = f"PR148 P2 E2E {run_id}"
    result = 0
    stage = "startup"

    def invite_fixture(label: str) -> tuple[str, str, str]:
        target_email = f"pr148-p2-{label}-{run_id}@example.invalid"
        link = db.auth.admin.generate_link({
            "type": "invite", "email": target_email,
            "options": {"data": {"username": f"pr148-{label}-{run_id}"}},
        })
        uid = str(link.user.id)
        token_hash = str(link.properties.hashed_token)
        created_users.append(uid)
        db.table("profiles").insert({
            "id": uid, "full_name": f"pr148-{label}-{run_id}", "role": "staff",
            "status": "pending", "invited_email": target_email,
            "invited_at": datetime.now(timezone.utc).isoformat(),
        }).execute()
        return uid, target_email, token_hash

    def check(label: str, ok: bool, detail: str = "") -> None:
        nonlocal result
        print(f"[{'PASS' if ok else 'FAIL'}] {label}" + (f" - {detail}" if not ok and detail else ""))
        if not ok:
            result = 1

    try:
        with sync_playwright() as playwright:
            stage = "admin login"
            browser = playwright.chromium.launch(headless=True)
            context = browser.new_context(base_url=base_url)
            page = context.new_page()
            page.goto("/login")
            page.fill("input[name=email]", email)
            page.fill("input[name=password]", password)
            page.click("#login-submit-btn")
            page.wait_for_url(lambda url: "/login" not in url, timeout=30000)
            smoke.relax_secure_cookies(context)
            cookie = next((c["value"] for c in context.cookies() if c["name"] == "access_token"), None)
            if not cookie:
                raise RuntimeError("admin session cookie unavailable")
            headers = {"Origin": base_url, "Referer": base_url + "/admin/users"}

            stage = "invite activation"
            activated_uid, _, token_hash = invite_fixture("activate")
            activation = context.request.post(
                f"{base_url}/activate",
                form={"token_hash": token_hash, "type": "invite", "display_name": f"P2 {run_id}",
                      "password": "StageP2-Password-881!", "confirm_password": "StageP2-Password-881!"},
                headers={"Origin": base_url}, max_redirects=0,
            )
            activated = db.table("profiles").select("status").eq("id", activated_uid).single().execute().data
            check("invite activation returns expected redirect and reaches active",
                  activation.status == 303
                  and activation.headers.get("location") == "/login?status=account_activated"
                  and activated["status"] == "active")

            stage = "active account cancellation guard"
            active_cancel = context.request.post(
                f"{base_url}/admin/users/cancel-invite", form={"target_uid": activated_uid},
                headers=headers, max_redirects=0,
            )
            active_profile = db.table("profiles").select("status").eq("id", activated_uid).single().execute().data
            check("active account is protected from cancellation",
                  active_cancel.status == 303 and "error=not_pending" in active_cancel.headers.get("location", "")
                  and active_profile["status"] == "active")

            stage = "concurrent invite cancellation"
            cancel_uid, _, _ = invite_fixture("cancel")
            def cancel_once():
                with httpx.Client(timeout=30, cookies={"access_token": cookie}) as client:
                    return client.post(f"{base_url}/admin/users/cancel-invite", data={"target_uid": cancel_uid},
                                       headers=headers, follow_redirects=False)
            with ThreadPoolExecutor(max_workers=2) as pool:
                responses = list(pool.map(lambda _n: cancel_once(), range(2)))
            locations = [res.headers.get("location", "") for res in responses]
            profile_rows = db.table("profiles").select("id").eq("id", cancel_uid).execute().data or []
            missing = False
            try:
                db.auth.admin.get_user_by_id(cancel_uid)
            except Exception as exc:
                from supabase_auth.errors import AuthApiError
                missing = isinstance(exc, AuthApiError) and int(getattr(exc, "status", 0)) == 404
            check("two concurrent cancel requests yield one Auth deletion and no profile",
                  sum("status=cancel_success" in loc for loc in locations) == 1 and not profile_rows and missing)

            stage = "reconciliation protects existing Auth account"
            reconcile_uid, _, _ = invite_fixture("reconcile")
            claim_id = str(uuid.uuid4())
            started_at = datetime.now(timezone.utc).isoformat()
            db.table("profiles").update({
                "status": "cancelling", "cancel_claim_id": claim_id,
                "cancel_claimed_at": started_at, "cancel_auth_started_at": started_at,
            }).eq("id", reconcile_uid).execute()
            reconcile = context.request.post(
                f"{base_url}/admin/users/reconcile-cancel", form={"target_uid": reconcile_uid},
                headers=headers, max_redirects=0,
            )
            reconciled_row = db.table("profiles").select("status,cancel_claim_id").eq("id", reconcile_uid).single().execute().data
            db.auth.admin.get_user_by_id(reconcile_uid)
            check("reconciliation retains cancelling while Auth user exists",
                  reconcile.status == 303 and "status=cancel_still_exists" in reconcile.headers.get("location", "")
                  and reconciled_row["status"] == "cancelling" and reconciled_row["cancel_claim_id"] == claim_id)

            stage = "formula route save"
            db.table("raw_materials").insert({
                "id": raw_material_id, "nama_dagang": marker, "kode_bahan_baku": f"P2-{run_id}",
                "tipe": "komposit", "perusahaan": "PT Erfi",
            }).execute()
            db.table("raw_materials").insert({
                "id": competing_raw_material_id, "nama_dagang": marker + " konkurensi",
                "kode_bahan_baku": f"P2-C-{run_id}", "tipe": "komposit", "perusahaan": "PT Erfi",
            }).execute()
            db.table("products").insert({
                "id": product_id, "nama_produk": marker, "perusahaan": "PT Erfi", "status_na": "aktif",
            }).execute()
            old_lines = [{"raw_material_id": raw_material_id, "percent_in_formula": "100", "variant_id": None}]
            db.rpc("replace_product_formula", {"p_product_id": product_id, "p_lines": old_lines}).execute()
            seeded_rows = db.table("product_formula_lines").select("raw_material_id,percent_in_formula")\
                .eq("product_id", product_id).execute().data or []
            seed_ok = len(seeded_rows) == 1 and seeded_rows[0]["raw_material_id"] == raw_material_id
            saved = context.request.post(
                f"{base_url}/products/{product_id}/edit", form={
                    "nama_produk": marker, "perusahaan": "PT Erfi", "formula_submitted": "1",
                    "raw_material_id": competing_raw_material_id, "percentage": "100", "variant_id": "",
                },
                headers=headers, max_redirects=0,
            )
            formula_rows = db.table("product_formula_lines").select("raw_material_id,percent_in_formula")\
                .eq("product_id", product_id).execute().data or []
            cookie = SimpleCookie()
            cookie.load(saved.headers.get("set-cookie", ""))
            flash_msg = next((unquote(cookie[name].value) for name in ("success_msg", "error_msg") if name in cookie), "")
            try:
                actual_percent = Decimal(str(formula_rows[0]["percent_in_formula"])) if len(formula_rows) == 1 else None
            except (InvalidOperation, TypeError, ValueError):
                actual_percent = None
            formula_ok = (
                seed_ok
                and saved.status == 303
                and saved.headers.get("location") == f"/products/{product_id}/edit"
                and "berhasil diperbarui" in flash_msg
                and len(formula_rows) == 1
                and formula_rows[0]["raw_material_id"] == competing_raw_material_id
                and formula_rows[0]["raw_material_id"] != seeded_rows[0]["raw_material_id"]
                and actual_percent == Decimal("100")
            )
            print(
                "[INFO] formula DB: seeded_old_fixture=" + str(seed_ok)
                + ", replacement_is_different=" + str(
                    len(formula_rows) == 1 and formula_rows[0]["raw_material_id"] != raw_material_id
                )
                + ", replacement_id_matches=" + str(
                    len(formula_rows) == 1 and formula_rows[0]["raw_material_id"] == competing_raw_material_id
                )
                + f", percent_decimal={actual_percent!r}, HTTP={saved.status}, "
                + f"Location={saved.headers.get('location', '')}, flash={'success' if 'berhasil diperbarui' in flash_msg else 'error/empty'}"
            )
            check("Bab II form saves formula through transactional RPC",
                  formula_ok,
                  f"HTTP={saved.status}, Location={saved.headers.get('location', '')}, "
                  f"flash={flash_msg!r}, seeded={seeded_rows!r}, expected_rm={competing_raw_material_id}, "
                  f"actual_rows={formula_rows!r}, decimal_percent={actual_percent!r}")

            stage = "soft-delete/formula race and rejected transaction"
            new_lines = [{"raw_material_id": raw_material_id,
                          "percent_in_formula": "100", "variant_id": None}]
            def race_delete():
                return db.table("products").update({
                    "is_deleted": True, "deleted_at": datetime.now(timezone.utc).isoformat(),
                }).eq("id", product_id).execute()
            def race_formula():
                return db.rpc("replace_product_formula", {"p_product_id": product_id, "p_lines": new_lines}).execute()
            with ThreadPoolExecutor(max_workers=2) as pool:
                delete_future = pool.submit(race_delete)
                formula_future = pool.submit(race_formula)
                delete_future.result()
                rpc_error = None
                try:
                    formula_future.result()
                except Exception as exc:
                    rpc_error = exc
            final_product = db.table("products").select("is_deleted").eq("id", product_id).single().execute().data
            final_lines = db.table("product_formula_lines").select("raw_material_id,percent_in_formula")\
                .eq("product_id", product_id).execute().data or []
            check("concurrent soft-delete/formula race leaves a consistent serialized result",
                  bool(final_product["is_deleted"]) and len(final_lines) == 1
                  and final_lines[0]["raw_material_id"] in {raw_material_id, competing_raw_material_id}
                  and ((rpc_error is None and final_lines[0]["raw_material_id"] == raw_material_id)
                       or (rpc_error is not None and final_lines[0]["raw_material_id"] == competing_raw_material_id)))
            try:
                db.rpc("replace_product_formula", {
                    "p_product_id": product_id,
                    "p_lines": [{"raw_material_id": raw_material_id, "percent_in_formula": "100", "variant_id": None}],
                }).execute()
                rejected = False
            except Exception as exc:
                rejected = getattr(exc, "code", None) == "P0002" or "sampah" in str(getattr(exc, "message", exc)).lower()
            after_reject = db.table("product_formula_lines").select("raw_material_id,percent_in_formula")\
                .eq("product_id", product_id).execute().data or []
            check("RPC rejects deleted product and preserves the last committed formula",
                  rejected and after_reject == final_lines)
            browser.close()
    except Exception as exc:  # no exception text: it may contain request details
        print(f"[FAIL] focused PR #148 staging E2E at {stage}: {type(exc).__name__}")
        result = 1
    finally:
        if product_id:
            try:
                db.table("product_formula_lines").delete().eq("product_id", product_id).execute()
                db.table("products").delete().eq("id", product_id).execute()
            except Exception:
                result = 1
        try:
            db.table("raw_materials").delete().eq("id", raw_material_id).execute()
            db.table("raw_materials").delete().eq("id", competing_raw_material_id).execute()
        except Exception:
            result = 1
        for uid in created_users:
            try:
                db.auth.admin.delete_user(uid)
            except Exception:
                pass
            try:
                db.table("profiles").delete().eq("id", uid).execute()
            except Exception:
                result = 1
        try:
            left_profiles = sum(1 for uid in created_users
                                if db.table("profiles").select("id").eq("id", uid).execute().data)
            left_auth = 0
            from supabase_auth.errors import AuthApiError
            for uid in created_users:
                try:
                    db.auth.admin.get_user_by_id(uid)
                    left_auth += 1
                except Exception as exc:
                    if not (isinstance(exc, AuthApiError) and int(getattr(exc, "status", 0)) == 404):
                        left_auth += 1
            left_products = db.table("products").select("id").eq("id", product_id).execute().data or []
            left_raw = db.table("raw_materials").select("id").eq("id", raw_material_id).execute().data or []
            left_competing_raw = db.table("raw_materials").select("id").eq("id", competing_raw_material_id).execute().data or []
            if left_profiles or left_auth or left_products or left_raw or left_competing_raw:
                result = 1
            clean = not (left_profiles or left_auth or left_products or left_raw or left_competing_raw)
            print(f"[{'PASS' if clean else 'FAIL'}] staging fixture cleanup verified")
        except Exception:
            result = 1
    return result


if __name__ == "__main__":
    raise SystemExit(main())
