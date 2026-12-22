"""Staging-only route E2E for PR #148. Requires local guarded launcher + admin env."""
from __future__ import annotations

import os
import re
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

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
    from app import object_store

    db = create_client(cfg["SUPABASE_URL"], cfg["SUPABASE_SERVICE_ROLE_KEY"])
    run_id = uuid.uuid4().hex[:12]
    created_users: list[str] = []
    product_id = None
    marker = f"PR148 E2E {run_id}"
    raw_material_id = None
    variant_ids: list[str] = []
    result = 0
    stage = "initialization"

    def new_auth_user(label: str) -> tuple[str, str]:
        user_email = f"e2e-pr148-{label}-{run_id}@example.invalid"
        auth_user = db.auth.admin.create_user({
            "email": user_email,
            "password": uuid.uuid4().hex + "Aa1!",
            "email_confirm": True,
        }).user
        uid = str(auth_user.id)
        created_users.append(uid)
        return uid, user_email

    try:
        with sync_playwright() as playwright:
            stage = "browser launch"
            browser = playwright.chromium.launch(headless=True)
            context = browser.new_context(base_url=base_url)
            page = context.new_page()
            page.goto("/login")
            page.fill("input[name=email]", email)
            page.fill("input[name=password]", password)
            page.click("#login-submit-btn")
            page.wait_for_url(lambda url: "/login" not in url, timeout=30000)
            smoke.relax_secure_cookies(context)

            headers = {"Origin": base_url}
            stage = "create/cancel pending invite"
            uid, invited_email = new_auth_user("cancel")
            now = datetime.now(timezone.utc).isoformat()
            db.table("profiles").insert({
                "id": uid,
                "full_name": f"e2e-pr148-cancel-{run_id}",
                "role": "staff",
                "status": "pending",
                "invited_email": invited_email,
                "invited_at": now,
            }).execute()
            response = context.request.post(
                f"{base_url}/admin/users/cancel-invite",
                form={"target_uid": uid}, headers=headers, max_redirects=0,
            )
            profile = db.table("profiles").select("id").eq("id", uid).execute().data or []
            assert response.status == 303 and "cancel_success" in response.headers.get("location", "") and not profile
            print("[PASS] cancel invite removes the claimed staging account")

            stage = "stale cancelling reconciliation and UI"
            stale_uid, stale_email = new_auth_user("reconcile-unstarted")
            claim_id = str(uuid.uuid4())
            now = datetime.now(timezone.utc).isoformat()
            stale_claim_time = datetime.now(timezone.utc).replace(year=datetime.now(timezone.utc).year - 1).isoformat()
            db.table("profiles").insert({
                "id": stale_uid,
                "full_name": f"e2e-pr148-reconcile-{run_id}",
                "role": "staff",
                "status": "cancelling",
                "cancel_claim_id": claim_id,
                "cancel_claimed_at": stale_claim_time,
                "cancel_auth_started_at": None,
                "invited_email": stale_email,
                "invited_at": now,
            }).execute()
            reconcile = context.request.post(
                f"{base_url}/admin/users/reconcile-cancel",
                form={"target_uid": stale_uid}, headers=headers, max_redirects=0,
            )
            current = db.table("profiles").select("status,cancel_claim_id,cancel_auth_started_at").eq("id", stale_uid).single().execute().data
            assert reconcile.status == 303 and "cancel_claim_recovered" in reconcile.headers.get("location", "")
            assert current["status"] == "pending" and current["cancel_claim_id"] is None
            db.auth.admin.get_user_by_id(stale_uid)
            print("[PASS] unstarted stale claim returns to pending without deleting Auth")

            started_uid, started_email = new_auth_user("reconcile-started")
            started_claim_id = str(uuid.uuid4())
            started_at = datetime.now(timezone.utc).isoformat()
            db.table("profiles").insert({
                "id": started_uid, "full_name": f"e2e-pr148-reconcile-started-{run_id}",
                "role": "staff", "status": "cancelling", "cancel_claim_id": started_claim_id,
                "cancel_claimed_at": stale_claim_time, "cancel_auth_started_at": started_at,
                "invited_email": started_email, "invited_at": now,
            }).execute()
            page.goto("/admin/users")
            row_match = re.search(
                r'<tr[^>]*data-user-id="' + re.escape(started_uid) + r'"[\s\S]*?</tr>', page.content(),
            )
            assert row_match and "Cancelling" in row_match.group(0)
            assert "/admin/users/reconcile-cancel" in row_match.group(0)
            assert "/admin/users/resend-invite" not in row_match.group(0)
            assert "/admin/users/cancel-invite" not in row_match.group(0)
            reconcile_started = context.request.post(
                f"{base_url}/admin/users/reconcile-cancel", form={"target_uid": started_uid},
                headers=headers, max_redirects=0,
            )
            current = db.table("profiles").select("status,cancel_claim_id").eq("id", started_uid).single().execute().data
            db.auth.admin.get_user_by_id(started_uid)
            assert reconcile_started.status == 303
            assert "status=cancel_still_exists" in reconcile_started.headers.get("location", "")
            assert current["status"] == "cancelling" and current["cancel_claim_id"] == started_claim_id
            print("[PASS] started cancellation remains cancelling while Auth exists; no repeat delete")

            stage = "variant atomic routes"
            raw_material_id = str(uuid.uuid4())
            v1, v2 = str(uuid.uuid4()), str(uuid.uuid4())
            variant_ids = [v1, v2]
            db.table("raw_materials").insert({
                "id": raw_material_id,
                "nama_dagang": f"PR148 E2E {run_id}",
                "kode_bahan_baku": f"PR148-E2E-{run_id}",
                "tipe": "komposit",
                "perusahaan": "PT Erfi",
            }).execute()
            db.table("raw_material_composition_variants").insert([
                {"id": v1, "raw_material_id": raw_material_id, "nama_varian": "A", "is_default": True},
                {"id": v2, "raw_material_id": raw_material_id, "nama_varian": "B", "is_default": False},
            ]).execute()
            response = context.request.post(
                f"{base_url}/raw-materials/{raw_material_id}/variants/{v2}/set-default",
                headers=headers, max_redirects=0,
            )
            assert response.status == 303
            response = context.request.post(
                f"{base_url}/raw-materials/{raw_material_id}/variants/{v1}/delete",
                headers=headers, max_redirects=0,
            )
            remaining = db.table("raw_material_composition_variants").select("id,is_default").eq("raw_material_id", raw_material_id).execute().data or []
            assert response.status == 303 and len(remaining) == 1 and remaining[0]["id"] == v2 and remaining[0]["is_default"]
            print("[PASS] variant routes use atomic RPC and retain one default")

            stage = "product create"
            created = context.request.post(
                f"{base_url}/products/add",
                form={"nama_produk": marker, "perusahaan": "PT Erfi", "status_na": "aktif"},
                headers=headers, max_redirects=0,
            )
            product_rows = db.table("products").select("id").eq("nama_produk", marker).execute().data or []
            assert created.status == 303 and len(product_rows) == 1
            product_id = str(product_rows[0]["id"])
            def upload_pdf(name: str, content: bytes):
                return context.request.post(
                    f"{base_url}/products/{product_id}/edit",
                    multipart={
                        "nama_produk": marker,
                        "perusahaan": "PT Erfi",
                        "status_na": "aktif",
                        "analisa_produk_jadi_file": {
                            "name": name,
                            "mimeType": "application/pdf",
                            "buffer": content,
                        }
                    },
                    headers=headers, max_redirects=0,
                )
            stage = "product PDF upload"
            first = upload_pdf("first.pdf", smoke.make_pdf("PR148-first"))
            if first.status != 303:
                print(f"[DIAG] product upload HTTP {first.status}; response body withheld")
            first_url = (db.table("products").select("analisa_produk_jadi_file_url").eq("id", product_id).single().execute().data or {}).get("analisa_produk_jadi_file_url")
            if not first_url:
                print(f"[DIAG] first upload HTTP {first.status}; stored PDF URL missing")
            stage = "product PDF replacement"
            second = upload_pdf("second.pdf", smoke.make_pdf("PR148-second"))
            second_url = (db.table("products").select("analisa_produk_jadi_file_url").eq("id", product_id).single().execute().data or {}).get("analisa_produk_jadi_file_url")
            assert first.status == 303 and second.status == 303 and first_url and second_url and first_url != second_url
            stage = "product PDF delete"
            deleted = context.request.post(
                f"{base_url}/products/{product_id}/delete-file",
                form={"field_name": "analisa_produk_jadi_file"},
                headers=headers, max_redirects=0,
            )
            final = db.table("products").select("analisa_produk_jadi_file_url").eq("id", product_id).single().execute().data or {}
            assert deleted.status == 303 and final.get("analisa_produk_jadi_file_url") is None
            print("[PASS] product PDF upload, replacement, and deletion complete")
            browser.close()
    except Exception as exc:  # never print request details or credential-bearing exception text
        print(f"[FAIL] PR #148 staging E2E at {stage}: {type(exc).__name__}")
        result = 1
    finally:
        if not product_id:
            try:
                rows = db.table("products").select("id").eq("nama_produk", marker).execute().data or []
                if len(rows) == 1:
                    product_id = str(rows[0]["id"])
            except Exception:
                result = 1
        if product_id:
            try:
                row = db.table("products").select("id,analisa_produk_jadi_file_url").eq("id", product_id).single().execute().data or {}
                url = row.get("analisa_produk_jadi_file_url")
                if url:
                    bucket, path = object_store.parse_storage_url(str(url))
                    if bucket and path:
                        object_store.remove_from_all_backends(bucket, path, client=db)
                db.table("products").delete().eq("id", product_id).execute()
                db.table("activity_logs").delete().eq("entity_id", product_id).execute()
            except Exception:
                result = 1
        if raw_material_id:
            try:
                if variant_ids:
                    db.table("raw_material_components").delete().in_("variant_id", variant_ids).execute()
                db.table("raw_material_composition_variants").delete().eq("raw_material_id", raw_material_id).execute()
                db.table("raw_materials").delete().eq("id", raw_material_id).execute()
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
    return result


if __name__ == "__main__":
    raise SystemExit(main())
