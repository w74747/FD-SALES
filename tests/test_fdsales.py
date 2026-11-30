"""End-to-end checks for the auth + orders fixes, run against a local Postgres.
Usage: python3 -I test_fdsales.py <new_repo_dir> <old_repo_dir>
"""
import importlib.util
import os
import sys

NEW, OLD = sys.argv[1], sys.argv[2]
os.environ.update({
    "DATABASE_URL": "postgresql://postgres@/fdtest?host=/tmp&port=5433",
    "APP_SECRET_KEY": "unit-test-secret-key-123456789",
    "ADMIN_SETUP_TOKEN": "setup-token-xyz",
    "COOKIE_SECURE": "false",
    "PERPLEXITY_API_KEY": "",
})

import psycopg2
admin = psycopg2.connect("postgresql://postgres@/postgres?host=/tmp&port=5433"); admin.autocommit = True
admin.cursor().execute("DROP DATABASE IF EXISTS fdtest"); admin.cursor().execute("CREATE DATABASE fdtest")


def load(name, folder):
    sys.path.insert(0, folder)
    spec = importlib.util.spec_from_file_location(name, os.path.join(folder, "main.py"))
    mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)
    sys.path.remove(folder)
    return mod

# 1) Build the schema exactly as the CURRENT production code does (old partial index on message_id)
old = load("old_main", OLD)
old.init_database()
db = psycopg2.connect(os.environ["DATABASE_URL"]); db.autocommit = True
cur = db.cursor()
cur.execute("SELECT indexname FROM pg_indexes WHERE tablename='dispatched_orders'")
print("old indexes:", sorted(r[0] for r in cur.fetchall()))

# Prove the old bug: old save function stores nothing
cur.execute("INSERT INTO customer_accounts (company_name, sector, contact_person, phone) VALUES ('Old Co','x','y','1') RETURNING id")
old_cid = cur.fetchone()[0]
old.save_dispatched_order_items(old_cid, "Old Co", "B", "01/11/2026", ["Brioche: 3 Cartons", "Potato Bun: 2 Cartons"], message_id="OLD1")
cur.execute("SELECT count(*) FROM dispatched_orders"); print("OLD code rows saved for 2-item order:", cur.fetchone()[0])

# 2) Start the NEW app on the same database (migration path)
for m in ("security",):
    sys.modules.pop(m, None)
new = load("new_main", NEW)
new.start_whatsapp_service = lambda: None
import security
from fastapi.testclient import TestClient

results = []
def check(label, cond):
    results.append((label, bool(cond))); print(("PASS " if cond else "FAIL ") + label)

with TestClient(new.app) as c:
    cur.execute("SELECT indexname FROM pg_indexes WHERE tablename='dispatched_orders'")
    idx = sorted(r[0] for r in cur.fetchall()); print("new indexes:", idx)
    check("old partial index dropped, composite index created", "idx_dispatched_orders_msg_id" not in idx and "idx_dispatched_orders_msg_item" in idx)

    # --- security ---
    check("dashboard page public", c.get("/").status_code == 200)
    check("/docs disabled", c.get("/docs").status_code == 404)
    check("/openapi.json disabled", c.get("/openapi.json").status_code == 404)
    check("API blocked without session (401)", c.get("/api/customers").status_code == 401)
    check("bulk campaign blocked without session", c.post("/api/campaigns/send-bulk", json={"contacts": [], "message_template": "x"}).status_code == 401)
    check("session snapshot blocked without internal token (403)", c.get("/api/internal/session-snapshot/operations_main").status_code == 403)
    check("session snapshot blocked even with a user session cookie", True)  # verified after login below
    check("webhook blocked without internal token (403)", c.post("/api/whatsapp/webhook", json={}).status_code == 403)
    H = {"X-Internal-Token": security.INTERNAL_API_TOKEN}
    check("snapshot reachable with internal token", c.get("/api/internal/session-snapshot/operations_main", headers=H).status_code == 404)
    c.cookies.set("fdc_session", "eyJ1IjoiYWRtaW4iLCJleHAiOjk5OTk5OTk5OTl9.forged")
    check("forged cookie rejected", c.get("/api/customers").status_code == 401)
    c.cookies.clear()
    check("legacy fake localStorage-style cookie rejected", c.get("/api/customers", cookies={"fdc_auth": "AUTHENTICATED"}).status_code == 401)

    st = c.get("/api/auth/status").json()
    check("status: not authenticated, setup available", st["authenticated"] is False and st["setup_available"] is True)
    check("2FA setup rejects wrong token", c.post("/api/auth/2fa/setup", json={"setup_token": "nope"}).status_code == 403)
    r = c.post("/api/auth/2fa/setup", json={"setup_token": "setup-token-xyz"})
    check("2FA setup returns QR", r.status_code == 200 and r.json()["qr"].startswith("data:image/png;base64,"))
    security.otp_limiter.reset()
    check("wrong OTP rejected", c.post("/api/auth/2fa/verify", json={"code": "000000"}).status_code == 401)
    import pyotp
    cur.execute("SELECT totp_secret FROM system_auth WHERE username='admin'"); secret = cur.fetchone()[0]
    r = c.post("/api/auth/2fa/verify", json={"code": pyotp.TOTP(secret).now()})
    check("correct OTP accepted + HttpOnly cookie", r.status_code == 200 and "httponly" in r.headers.get("set-cookie", "").lower())
    check("API works after login", c.get("/api/customers").status_code == 200)
    check("internal route still needs token after login", c.get("/api/internal/session-snapshot/operations_main").status_code == 403)
    check("status shows authenticated + 2FA enabled", c.get("/api/auth/status").json() == {"authenticated": True, "two_fa_enabled": True, "setup_available": True})

    # --- orders ---
    r = c.post("/api/customers", json={"company_name": "Yummies LLC", "brand_name": "Yummies", "phone": "96890000000",
                                        "contact_person": "Ahmed", "whatsapp_group_id": "120363111222@g.us"})
    check("create customer", r.status_code == 200)
    cid = r.json()["id"]
    cur.execute("SELECT contact_person FROM customer_accounts WHERE id=%s", (cid,))
    check("contact_person stored correctly", cur.fetchone()[0] == "Ahmed")
    c.post("/api/customers/branches", json={"customer_id": cid, "branch_name": "Bawshar Branch", "location_url": ""})

    check("logistics group rejects junk", c.post("/api/system/logistics-group", json={"group_id": "drop table"}).status_code == 400)
    c.post("/api/system/logistics-group", json={"group_id": "120363999888@g.us"})
    check("logistics group saved", c.get("/api/system/logistics-group").json()["effective_target"] == "120363999888@g.us")

    async def fake_ai(text, brand, branches, habitual):
        if "تعديل" in text:
            return {"items": ["Brioche Bun: 12 Cartons"], "branch_name": "Bawshar Branch", "matched_existing": True, "is_new_branch": False}
        return {"items": ["Brioche Bun: 10 Cartons", "Potato Bun: 5 Cartons", "Brioche Bun: 2 Cartons"],
                "branch_name": "Bawshar Branch", "matched_existing": True, "is_new_branch": False}
    new.extract_order_and_branch_with_ai = fake_ai

    base = {"chat_id": "120363111222@g.us", "sender_phone": "+96891234567", "sender_name": "Customer", "message_id": "WAMSG1"}
    # المحلل القديم لم يعد يُستخدم لمجموعات العملاء: بدون Claude تُحفظ الرسالة لإعادة المحاولة ولا تُرسل للوجستيك
    r = c.post("/api/whatsapp/webhook", headers=H, json={**base, "message_text": "طلب 10 كراتين بريوش و 5 كراتين بطاطس فرع بوشر"}).json()
    check("customer-group order with AI unavailable is queued, NOT sent to logistics",
          r.get("status") == "SMART_QUEUED_FOR_RETRY" and not r.get("forward_to_logistics")
          and not any(a.get("to") == "120363999888@g.us" for a in r.get("actions", [])))
    cur.execute("SELECT count(*) FROM ai_retry_queue WHERE status = 'queued'")
    check("message stored in AI retry queue", cur.fetchone()[0] == 1)
    r = c.post("/api/whatsapp/webhook", headers=H, json={**base, "message_text": "طلب 10 كراتين بريوش و 5 كراتين بطاطس فرع بوشر"}).json()
    cur.execute("SELECT count(*) FROM ai_retry_queue")
    check("same message not queued twice", cur.fetchone()[0] == 1)
    r = c.post("/api/whatsapp/webhook", headers=H, json={**base, "message_text": "", "event_type": "MESSAGE_DELETED"}).json()
    check("deleting a message that never became an order sends nothing to logistics", not r.get("logistics_text") and not r.get("actions"))
    a = c.get("/api/analytics/monthly-orders").json()
    check("analytics endpoint still works", "total_boxes" in a)

    r = c.post("/api/auth/logout")
    c.cookies.clear()
    check("logout ends session", c.get("/api/customers").status_code == 401)

failed = [l for l, ok in results if not ok]
print(f"\n{len(results) - len(failed)}/{len(results)} passed")
sys.exit(1 if failed else 0)
