"""Catalog import + unit conversion, using the user's real Assortment file.
Usage: python3 -I test_catalog.py <repo> <assortment.xlsx>
"""
import importlib.util, io, os, sys
REPO, XLSX = sys.argv[1], sys.argv[2]
os.environ.update({"DATABASE_URL": "postgresql://postgres@/fdcat?host=/tmp&port=5433", "APP_SECRET_KEY": "unit-test-secret-key-123456789",
                   "ADMIN_SETUP_TOKEN": "tok", "COOKIE_SECURE": "false", "ANTHROPIC_API_KEY": "test-key"})
import psycopg2, pyotp, openpyxl
a = psycopg2.connect("postgresql://postgres@/postgres?host=/tmp&port=5433"); a.autocommit = True
a.cursor().execute("DROP DATABASE IF EXISTS fdcat"); a.cursor().execute("CREATE DATABASE fdcat"); a.close()
sys.path.insert(0, REPO)
spec = importlib.util.spec_from_file_location("m", os.path.join(REPO, "main.py")); m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
import order_engine as _oe
from datetime import datetime as _dt
_oe.now_local = lambda: _dt(2026, 11, 18, 9, 0, tzinfo=_oe.BUSINESS_TZ)  # الاختبارات مكتوبة بتواريخ 18-20 نوفمبر
m.start_whatsapp_service = lambda: None
import ai_client, security, catalog, knowledge
from fastapi.testclient import TestClient

SCRIPT = {}
ANSWER_PROMPTS = []
async def fake_ai(system, content, tool, use_vision=False, max_tokens=2000, **kw):
    t = [c for c in content if c["type"] == "text"][-1]["text"]
    if tool["name"] == "answer_customer":
        ANSWER_PROMPTS.append("\n".join(c["text"] for c in content if c["type"] == "text")); return {"can_answer": True, "answer": "ok"}
    return SCRIPT.get(t.split('"""')[-2].strip())
ai_client.call_tool = fake_ai
res = []
def check(label, cond): res.append(bool(cond)); print(("PASS " if cond else "FAIL ") + label)
H = {"X-Internal-Token": security.INTERNAL_API_TOKEN}
LOG = "120363999888777666@g.us"
raw = open(XLSX, "rb").read()

with TestClient(m.app) as c:
    c.post("/api/auth/2fa/setup", json={"setup_token": "tok"})
    conn = m.get_db_connection(); cur = conn.cursor(); cur.execute("SELECT totp_secret FROM system_auth"); s = cur.fetchone()["totp_secret"]; conn.close()
    c.post("/api/auth/2fa/verify", json={"code": pyotp.TOTP(s).now()})
    c.post("/api/system/order-routing", json={"data_entry_target": "", "group_silent": False})  # هذا الاختبار يغطي أسئلة التأكيد في المجموعة
    c.post("/api/system/logistics-group", json={"group_id": LOG})

    check("import endpoint protected (no session)", TestClient(m.app).post("/api/products/import", files={"file": ("a.xlsx", raw)}).status_code == 401)
    r = c.post("/api/products/import", files={"file": ("Assortment.xlsx", raw, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")}).json()
    print("   import:", {k: r[k] for k in ("sheet", "total", "created", "updated")}, "incomplete:", len(r["incomplete"]), "inconsistent:", r["inconsistent"])
    check("real file imported: 331 products created", r["total"] == 331 and r["created"] == 331)
    check("incomplete specs reported (29) + Spring Rolls conflict (1×14≠32)", len(r["incomplete"]) == 29 and r["inconsistent"][0]["sku"] == "0911")
    r2 = c.post("/api/products/import", files={"file": ("Assortment.xlsx", raw)}).json()
    check("re-import updates by code, no duplicates", r2["created"] == 0 and r2["updated"] == 331)
    prods = {p["sku"]: p for p in c.get("/api/products").json()}
    check("Kucu products present with pack specs (0165: 95g, 3 pcs/pack)", float(prods["0165"]["piece_weight_g"]) == 95 and float(prods["0165"]["pieces_per_pack"]) == 3)
    check("legacy display fields filled (weight_spec / carton spec)", prods["0131"]["weight_spec"] == "65 g" and "72 pcs/box" in prods["0131"]["carton_pack_spec"])
    check("invalid file rejected cleanly", c.post("/api/products/import", files={"file": ("x.xlsx", b"not excel")}).status_code == 400)

    ex = c.get("/api/products/export")
    wb = openpyxl.load_workbook(io.BytesIO(ex.content)); ws = wb.active
    check("export: xlsx with 331 rows + headers", ex.status_code == 200 and ws.max_row == 332 and ws["A1"].value == "Product Code")
    r3 = c.post("/api/products/import", files={"file": ("export.xlsx", ex.content)}).json()
    check("exported file can be re-imported (round trip)", r3["total"] == 331 and r3["created"] == 0)

    check("fix missing spec inline: 0166 packs/box=20 -> 120 pcs/box",
          c.post("/api/products/0166/specs", json={"packs_per_box": 20}).status_code == 200 and float({p["sku"]: p for p in c.get("/api/products").json()}["0166"]["pieces_per_box"]) == 120)

    # customers + orders
    db = psycopg2.connect(os.environ["DATABASE_URL"]); db.autocommit = True; q = db.cursor()
    def customer(name, group, branches):
        cid = c.post("/api/customers", json={"company_name": name, "brand_name": name, "phone": "968", "whatsapp_group_id": group}).json()["id"]
        for b in branches: c.post("/api/customers/branches", json={"customer_id": cid, "branch_name": b, "location_url": ""})
        return cid
    KU, FL = "444@g.us".rjust(26, "4"), "111@g.us".rjust(26, "1")
    ku = customer("Kucu", KU, ["KUCU BARKA", "KUCU ALKWAIR OLD"])
    fl = customer("Fletcher", FL, ["Sohar Branch", "Barka Branch"])
    c.post(f"/api/customers/{ku}/order-profile", json={"default_unit": "Packets", "products": [
        {"alias": '5"', "product": 'Bun KUCU 5" 95g [0165]', "unit": "Packets", "price": 0.45, "price_unit": "Packets"},
        {"alias": "12nch", "product": "Matafy roll KUCU with sesame seeds 160g [0168]", "unit": "Packets", "price": "0.300", "price_unit": "Packets"}]})
    c.post(f"/api/customers/{fl}/order-profile", json={"default_unit": "Cartons", "products": [
        {"alias": "Brioche buns 6 PC", "product": "Brioche Bun 6pcs [0131]", "unit": "Cartons", "price": 0.07, "price_unit": "Pieces"}]})
    check("invalid price rejected", c.post(f"/api/customers/{fl}/order-profile", json={"products": [{"product": "X", "price": -1}]}).status_code == 400)
    prof = c.get(f"/api/customers/{ku}/order-profile").json()
    check("customer product picked from catalog stores code separately", prof["products"][0]["sku"] == "0165" and prof["products"][0]["product"] == 'Bun KUCU 5" 95g')

    SCRIPT["kucu"] = {"kind": "new_order", "delivery_date": "2026-11-20", "confidence": 0.95, "needs_confirmation": False, "ambiguity": "none", "customer_language": "en",
                      "lines": [{"branch": "KUCU BARKA", "product": '5"', "quantity": 180, "unit": "Packets"}, {"branch": "KUCU ALKWAIR OLD", "product": "12nch", "quantity": 30, "unit": "Packets"}]}
    r = c.post("/api/whatsapp/webhook", headers=H, json={"chat_id": KU, "sender_phone": "+968", "sender_name": "Diaan", "message_text": "kucu", "message_id": "K1"}).json()
    lg = [x["text"] for x in r["actions"] if x["to"] == LOG][0]
    print("   ", lg.split("----------------------------------------")[-1].strip().replace("\n", " | "))
    # 180 pkts x 3 = 540 pcs x 95g = 51.3kg ; 30 pkts x 2 = 60 pcs x 160g = 9.6kg  => 600 pcs, 60.9 kg
    check("Kucu packets converted: 600 pcs · 60.9 kg in logistics total", "≈ 600 pcs · 60.9 kg" in lg)
    check("prices never appear in the logistics message", "OMR" not in lg and "0.45" not in lg)

    SCRIPT["Brioche 6pcs: Sohar 10 ctn, Barka 20 ctn"] = {"kind": "new_order", "delivery_date": "2026-11-20", "confidence": 0.95, "needs_confirmation": False, "ambiguity": "none", "customer_language": "en",
                    "lines": [{"branch": "Sohar Branch", "product": "Brioche Bun 6pcs", "quantity": 10, "unit": "cartoon"}, {"branch": "Barka Branch", "product": "Brioche Bun 6pcs", "quantity": 20, "unit": "ctn"}]}
    r = c.post("/api/whatsapp/webhook", headers=H, json={"chat_id": FL, "sender_phone": "+968", "sender_name": "Waleed", "message_text": "Brioche 6pcs: Sohar 10 ctn, Barka 20 ctn", "message_id": "F1"}).json()
    lg = [x["text"] for x in r["actions"] if x["to"] == LOG][0]
    q.execute("SELECT DISTINCT product_sku FROM order_lines l JOIN order_batches b ON b.id=l.batch_id WHERE b.customer_id=%s", (fl,))
    check("product without customer list matched to catalog by unique name (0131)", [x[0] for x in q.fetchall()] == ["0131"])
    check("Fletcher cartons converted: 30 ctn × 72 = 2,160 pcs · 140.4 kg", "≈ 2,160 pcs · 140.4 kg" in lg)

    batches = c.get("/api/orders/batches").json()
    tot = {b["company_name"]: b["totals"] for b in batches}
    check("cartons + packets now comparable: totals in pieces/kg per order", tot["Kucu"]["pieces"] == 600 and tot["Fletcher"]["pieces"] == 2160 and tot["Kucu"]["complete"])
    print("    values:", {k: (v["value_omr"], v["value_complete"]) for k, v in tot.items()})
    check("Kucu value with its own prices: 180×0.450 + 30×0.300 = 90.000 OMR", tot["Kucu"]["value_omr"] == 90.0 and tot["Kucu"]["value_complete"])
    check("Fletcher price per PIECE on a CARTON order: 2,160 pcs × 0.070 = 151.200 OMR", tot["Fletcher"]["value_omr"] == 151.2)

    # price change: existing order keeps its price snapshot, new orders use the new price
    prof = c.get(f"/api/customers/{ku}/order-profile").json()
    prof["products"][0]["price"] = 0.5
    c.post(f"/api/customers/{ku}/order-profile", json={"products": prof["products"]})
    hist = c.get(f"/api/customers/{ku}/price-history").json()
    check("price change logged in history (0.450 → 0.500)", float(hist[0]["old_price"]) == 0.45 and float(hist[0]["new_price"]) == 0.5)
    SCRIPT["Additional KUCU BARKA 5in 20 pkts"] = {"kind": "addition", "delivery_date": "2026-11-20", "confidence": 0.95, "needs_confirmation": False, "ambiguity": "none", "customer_language": "en",
        "lines": [{"branch": "KUCU BARKA", "product": '5"', "quantity": 20, "unit": "Packets"}]}
    c.post("/api/whatsapp/webhook", headers=H, json={"chat_id": KU, "sender_phone": "+968", "sender_name": "Diaan", "message_text": "Additional KUCU BARKA 5in 20 pkts", "message_id": "K2"})
    SCRIPT["Next order KUCU BARKA 5in 100 pkts"] = {"kind": "new_order", "delivery_date": "2026-11-22", "confidence": 0.95, "needs_confirmation": False, "ambiguity": "none", "customer_language": "en",
        "lines": [{"branch": "KUCU BARKA", "product": '5"', "quantity": 100, "unit": "Packets"}]}
    c.post("/api/whatsapp/webhook", headers=H, json={"chat_id": KU, "sender_phone": "+968", "sender_name": "Diaan", "message_text": "Next order KUCU BARKA 5in 100 pkts", "message_id": "K3"})
    vals = {(b["company_name"], b["delivery_date"]): b["totals"]["value_omr"] for b in c.get("/api/orders/batches").json()}
    print("    after price change:", vals)
    check("existing order keeps the price at order time: (200×0.450)+9 = 99.000", vals[("Kucu", "2026-11-20")] == 99.0)
    check("new order uses the new price: 100×0.500 = 50.000", vals[("Kucu", "2026-11-22")] == 50.0)

    # bot and prices
    c.post("/api/system/assistant-settings", json={"auto_reply_enabled": True})
    SCRIPT["What is the price of the 5 inch bun?"] = {"kind": "inquiry", "lines": [], "confidence": 0.9, "needs_confirmation": False, "ambiguity": "none",
        "customer_language": "en", "issue_category": "price", "issue_summary": "سؤال عن السعر"}
    c.post("/api/whatsapp/webhook", headers=H, json={"chat_id": KU, "sender_phone": "+968", "sender_name": "Diaan", "message_text": "What is the price of the 5 inch bun?", "message_id": "K4"})
    check("prices NOT given to the bot unless allowed for this customer", ANSWER_PROMPTS and "AGREED PRICES" not in ANSWER_PROMPTS[-1])
    c.post(f"/api/customers/{ku}/order-profile", json={"share_prices_with_bot": True})
    c.post("/api/whatsapp/webhook", headers=H, json={"chat_id": KU, "sender_phone": "+968", "sender_name": "Diaan", "message_text": "What is the price of the 5 inch bun?", "message_id": "K5"})
    pr = ANSWER_PROMPTS[-1]
    check("when allowed: bot sees ONLY this customer's prices (Kucu 0.500), never Fletcher's", "AGREED PRICES FOR THIS CUSTOMER ONLY" in pr and "0.500 OMR per Packets" in pr and "0.070" not in pr)

    conn = m.get_db_connection(); cur = conn.cursor()
    check("ambiguous name (two 'Potato Bun 4pcs': 0122 & 0142) is NOT auto-matched", catalog.find_sku(cur, "Potato Bun 4pcs") is None)
    check("unknown unit (Trays) -> not converted, flagged", catalog.line_metrics(prods["0131"], 3, "Trays")["pieces"] is None)
    kb = knowledge.build_context(cur); conn.close()
    check("bot knowledge now includes shelf life + thawing from catalog", "Bun KUCU 5\" 95g" in kb and "Thawing 60 min" in kb and "365" in kb)

print(f"\n{sum(res)}/{len(res)} passed"); sys.exit(0 if all(res) else 1)
