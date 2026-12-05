"""Manual orders from the dashboard (registered customer / cash sales) + installable app (PWA) files.
Usage: python3 -I test_manual_orders.py <repo>
"""
import importlib.util, os, sys
REPO = sys.argv[1]
os.environ.update({"DATABASE_URL": "postgresql://postgres@/fdmanual?host=/tmp&port=5433", "APP_SECRET_KEY": "unit-test-secret-key-123456789",
                   "ADMIN_SETUP_TOKEN": "tok", "COOKIE_SECURE": "false", "ANTHROPIC_API_KEY": "test-key"})
import psycopg2, pyotp
a = psycopg2.connect("postgresql://postgres@/postgres?host=/tmp&port=5433"); a.autocommit = True
a.cursor().execute("DROP DATABASE IF EXISTS fdmanual"); a.cursor().execute("CREATE DATABASE fdmanual"); a.close()
sys.path.insert(0, REPO)
spec = importlib.util.spec_from_file_location("m", os.path.join(REPO, "main.py")); m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
import order_engine as oe
from datetime import datetime
oe.now_local = lambda: datetime(2026, 12, 6, 9, 0, tzinfo=oe.BUSINESS_TZ)
m.start_whatsapp_service = lambda: None
from fastapi.testclient import TestClient

sent = []
async def fake_send(to, text): sent.append({"to": to, "text": text}); return True
m.send_whatsapp_direct = fake_send

res = []
def check(label, cond):
    res.append(bool(cond)); print(("PASS " if cond else "FAIL ") + label)
LOG, DE = "120363999888777666@g.us", "120363555444333222@g.us"

with TestClient(m.app) as c:
    # -------- PWA files are public (the phone fetches them before login) --------
    print("-- installable app --")
    r = c.get("/manifest.webmanifest")
    check("manifest is public and installable", r.status_code == 200 and r.json()["display"] == "standalone"
          and {i["sizes"] for i in r.json()["icons"]} >= {"192x192", "512x512"})
    check("service worker is public and never caches /api/", c.get("/sw.js").status_code == 200 and "/api/" in c.get("/sw.js").text)
    for p in ("/app-icon-192.png", "/app-icon-512.png", "/app-icon-maskable-512.png", "/apple-touch-icon.png"):
        r = c.get(p)
        check(f"{p} served as PNG", r.status_code == 200 and r.content[:4] == b"\x89PNG")
    check("API still needs login", c.get("/api/orders/manual/cash-customers").status_code == 401)
    html = c.get("/").text
    check("dashboard links the manifest + apple icon + manual-order tab", 'rel="manifest"' in html and "apple-touch-icon" in html
          and 'id="tab-manual-order"' in html and "openMobileNav" in html)

    c.post("/api/auth/2fa/setup", json={"setup_token": "tok"})
    conn = m.get_db_connection(); cur = conn.cursor(); cur.execute("SELECT totp_secret FROM system_auth"); s = cur.fetchone()["totp_secret"]; conn.close()
    c.post("/api/auth/2fa/verify", json={"code": pyotp.TOTP(s).now()})
    c.post("/api/system/logistics-group", json={"group_id": LOG})
    c.post("/api/system/order-routing", json={"data_entry_target": DE})
    cid = c.post("/api/customers", json={"company_name": "Magic Designs Glob. Trd. EST", "brand_name": "Fletcher Burger",
                                         "phone": "96890000001"}).json()["id"]
    c.post("/api/customers/branches", json={"customer_id": cid, "branch_name": "Al Amerat Branch", "location_url": "", "city": "Muscat"})

    # -------- registered customer --------
    print("\n-- registered customer --")
    sent.clear()
    r = c.post("/api/orders/manual", json={"order_type": "registered", "customer_id": cid, "delivery_date": "2026-12-07",
              "lines": [{"branch": "Al Amerat Branch", "product": "Brioche Buns 65g [0101]", "quantity": 15, "unit": "Cartons"}],
              "po_reference": "LPO-7781", "contact_name": "Ahmed", "contact_phone": "91234567",
              "location_url": "https://maps.app.goo.gl/abc", "notes": "Deliver before 7 am"})
    d = r.json()
    check("order created and routed to data entry with an FD ref", r.status_code == 200 and d["routed_to"] == "data_entry" and d["ref"].startswith("FD-"))
    msg = [x["text"] for x in sent if x["to"] == DE]
    check("data entry got the message", len(msg) == 1)
    t = msg[0] if msg else ""
    print("   ", t.replace("\n", "\n    "))
    check("... with the customer, branch, product (SKU tag stripped) and total", "Magic Designs Glob. Trd. EST" in t and "(Fletcher Burger)" in t
          and "Al Amerat Branch" in t and "Brioche Buns 65g: 15 Cartons" in t and "[0101]" not in t)
    check("... order type Registered Customer", "Registered Customer" in t)
    check("... PO, contact (+968), location and notes", "LPO-7781" in t and "Ahmed +96891234567" in t and "maps.app.goo.gl/abc" in t
          and "Deliver before 7 am" in t)
    check("nothing goes to logistics before finance approval", not [x for x in sent if x["to"] == LOG])

    r = c.post("/api/orders/manual", json={"order_type": "registered", "customer_id": cid, "delivery_date": "2026-12-07",
              "lines": [{"branch": "Al Amerat Branch", "product": "Brioche Buns 65g", "quantity": 15, "unit": "Cartons"}]})
    check("same order again -> unchanged (one order per customer per date)", r.json()["status"] == "unchanged")

    # -------- cash sales --------
    print("\n-- cash sales --")
    sent.clear()
    r = c.post("/api/orders/manual", json={"order_type": "cash", "cash_name": "Al Noor Cafeteria", "cash_phone": "9988 7766",
              "delivery_date": "2026-12-08", "lines": [{"product": "Potato Bun 4pcs", "quantity": 6, "unit": "Packs"}]})
    d = r.json()
    check("cash order created", r.status_code == 200 and d["status"] == "created" and d["ref"])
    t = [x["text"] for x in sent if x["to"] == DE][0]
    print("   ", t.replace("\n", "\n    "))
    check("... marked Cash Sales Order, default branch Main", "Cash Sales Order" in t and "Main" in t and "+96899887766" in t and "Potato Bun 4pcs: 6 Packs" in t)
    cash_id = d["customer_id"]
    cash = c.get("/api/orders/manual/cash-customers").json()
    check("cash customer saved with normalised phone", any(x["id"] == cash_id and x["phone"] == "96899887766" for x in cash))
    r = c.post("/api/orders/manual", json={"order_type": "cash", "cash_name": "al noor cafeteria", "cash_phone": "99887766",
              "delivery_date": "2026-12-09", "lines": [{"product": "Potato Bun 4pcs", "quantity": 2, "unit": "Packs"}]})
    check("same phone reuses the cash customer (no duplicates)", r.json()["customer_id"] == cash_id
          and len(c.get("/api/orders/manual/cash-customers").json()) == 1)
    conn = m.get_db_connection(); cur = conn.cursor()
    cur.execute("SELECT 1 FROM customer_branches WHERE customer_id = %s;", (cash_id,))
    check("no branch auto-registered for cash customers", cur.fetchone() is None)
    conn.close()

    # -------- approval -> digest shows cash tag --------
    print("\n-- approval & digest --")
    subs = c.get("/api/orders/submissions").json()
    subs = subs.get("items", subs) if isinstance(subs, dict) else subs
    for sub in subs:
        c.post(f"/api/orders/submissions/{sub['id']}/approve", json={"erp_order_no": f"BKLSO-2026{sub['id']:05d}"})
    dg = c.get("/api/orders/logistics-digest").json()
    text = dg.get("text") or dg.get("preview") or str(dg)
    check("digest lists the cash order as Cash Sales Order", "Al Noor Cafeteria — Cash Sales Order" in text)
    pdf = c.get("/api/orders/logistics-digest.pdf")
    check("digest PDF still builds", pdf.status_code == 200 and pdf.content[:4] == b"%PDF")

    # -------- validation --------
    print("\n-- validation --")
    check("no lines -> 400", c.post("/api/orders/manual", json={"order_type": "registered", "customer_id": cid, "lines": []}).status_code == 400)
    check("cash without name -> 400", c.post("/api/orders/manual", json={"order_type": "cash", "lines": [{"product": "X", "quantity": 1}]}).status_code == 400)
    check("registered without customer -> 400", c.post("/api/orders/manual", json={"order_type": "registered", "lines": [{"product": "X", "quantity": 1}]}).status_code == 400)
    check("date far ahead -> 400", c.post("/api/orders/manual", json={"order_type": "registered", "customer_id": cid, "delivery_date": "2027-06-01",
                                                                      "lines": [{"product": "X", "quantity": 1}]}).status_code == 400)

print(f"\n{sum(res)}/{len(res)} passed")
sys.exit(0 if all(res) else 1)
