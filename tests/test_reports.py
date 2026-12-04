"""Management reports: metrics correctness, rendering, Excel, scheduling.
Usage: python3 -I test_reports.py <repo> <assortment.xlsx> <out_html>
"""
import asyncio, importlib.util, io, json, os, re, sys
from datetime import date, datetime, timedelta, timezone
REPO, XLSX, OUT = sys.argv[1], sys.argv[2], sys.argv[3]
os.environ.update({"DATABASE_URL": "postgresql://postgres@/fdrep?host=/tmp&port=5433", "APP_SECRET_KEY": "unit-test-secret-key-123456789",
                   "ADMIN_SETUP_TOKEN": "tok", "COOKIE_SECURE": "false", "ANTHROPIC_API_KEY": "test-key", "RAILWAY_PUBLIC_DOMAIN": "fd-sales.up.railway.app"})
import psycopg2, pyotp, openpyxl
a = psycopg2.connect("postgresql://postgres@/postgres?host=/tmp&port=5433"); a.autocommit = True
a.cursor().execute("DROP DATABASE IF EXISTS fdrep"); a.cursor().execute("CREATE DATABASE fdrep"); a.close()
sys.path.insert(0, REPO)
spec = importlib.util.spec_from_file_location("m", os.path.join(REPO, "main.py")); m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
m.start_whatsapp_service = lambda: None
import ai_client, reports, order_engine
from fastapi.testclient import TestClient

NARR_INPUT = []
async def fake_ai(system, content, tool, use_vision=False, max_tokens=2000, **kw):
    if tool["name"] == "write_report_text":
        NARR_INPUT.append(content[0]["text"])
        return {"headline": "نمو قوي في أكتوبر بقيادة Kucu مع تراجع ND Burg",
                "executive_summary": "ارتفعت قيمة الطلبيات مقارنة بسبتمبر، وتركّز النمو في عميل Kucu. تراجع ND Burg يستدعي متابعة، كما سُجلت شكوى عالية الخطورة على خبز البطاطس.",
                "highlights": ["انضمام عميل جديد (Yummies)", "نمو Kucu", "وسيط زمن الرد 15 دقيقة"],
                "risks": ["توقف Fletcher Waleed عن الطلب", "تراجع ND Burg", "شكوى عفن على Potato Bun"],
                "recommendations": ["زيارة ND Burg لمعرفة سبب التراجع", "متابعة شكوى الجودة مع الإنتاج", "التواصل مع Fletcher Waleed"],
                "sales_comment": "بلغت قيمة الطلبيات 416.000 ر.ع بنمو 15.6% عن سبتمبر، واستحوذ Kucu وحده على 240.000 ر.ع. يظل الاعتماد على أكبر ثلاثة عملاء مرتفعاً (92.3%) ما يستدعي توسيع القاعدة. منتج Potato Bun 6pcs بلا سعر مسجل لدى Fletcher Burger ويجب استكماله.", "customers_comment": "انضم Yummies كعميل جديد، بينما توقف Fletcher Waleed عن الطلب هذا الشهر، وتراجع ND Burg بنسبة 50%. في المقابل نما Kucu بنسبة 166.7%.", "team_comment": "حقق Simbu 120% من هدفه بفضل Kucu، بينما بلغ تحقيق Omar 35.2% رغم إدارته ثلاثة عملاء نشطين. وسيط زمن الرد 15 دقيقة، مع محادثة واحدة دون رد خلال 24 ساعة.", "quality_comment": "سُجلت شكوى عالية الخطورة (عفن) على Potato Bun 4pcs بمعدل 7.81 لكل 10,000 حبة، وتحتاج متابعة فورية مع الإنتاج. تحولت عينة Potato Bun إلى طلب بقيمة 32.000 ر.ع."}
ai_client.call_tool = fake_ai
sent = []
async def fake_send(to, text): sent.append({"to": to, "text": text}); return True
m.send_whatsapp_direct = fake_send

res = []
def check(label, cond): res.append(bool(cond)); print(("PASS " if cond else "FAIL ") + label)
MCT = timezone(timedelta(hours=4))

with TestClient(m.app) as c:
    c.post("/api/auth/2fa/setup", json={"setup_token": "tok"})
    conn = m.get_db_connection(); cur = conn.cursor(); cur.execute("SELECT totp_secret FROM system_auth"); s = cur.fetchone()["totp_secret"]; conn.close()
    c.post("/api/auth/2fa/verify", json={"code": pyotp.TOTP(s).now()})
    c.post("/api/system/order-routing", json={"data_entry_target": "", "group_silent": False})  # هذا الاختبار يغطي أسئلة التأكيد في المجموعة
    c.post("/api/products/import", files={"file": ("a.xlsx", open(XLSX, "rb").read())})
    c.post("/api/system/assistant-settings", json={"admin_alert_phone": "96895555555", "auto_reply_enabled": False, "auto_reports_enabled": True})

    db = psycopg2.connect(os.environ["DATABASE_URL"]); db.autocommit = True; q = db.cursor()
    q.execute("INSERT INTO sales_executives (name, employee_code, phone_number, region, monthly_target) VALUES ('Omar','R1','96891111111','Muscat', 500) RETURNING id"); omar = q.fetchone()[0]
    q.execute("INSERT INTO sales_executives (name, employee_code, phone_number, region, monthly_target) VALUES ('Simbu','R2','96892222222','Batinah', 200) RETURNING id"); simbu = q.fetchone()[0]
    def cust(name, region, rep, group):
        q.execute("""INSERT INTO customer_accounts (company_name, brand_name, sector, region, contact_person, phone, assigned_rep_id, whatsapp_group_id)
                     VALUES (%s,%s,'Restaurants',%s,'x','968',%s,%s) RETURNING id""", (name, name, region, rep, group)); return q.fetchone()[0]
    KU = cust("Kucu", "Batinah", simbu, "444@g.us")
    FL = cust("Fletcher Burger", "Muscat", omar, "111@g.us")
    ND = cust("ND Burg", "Dhofar", omar, "222@g.us")
    WT = cust("Fletcher Waleed", "Batinah", None, "333@g.us")
    YM = cust("Yummies", "Muscat", omar, "555@g.us")
    bid = [0]
    def order(cid, d, lines):
        q.execute("INSERT INTO order_batches (customer_id, delivery_date) VALUES (%s,%s) RETURNING id", (cid, d)); b = q.fetchone()[0]
        for br, sku, qty, unit, price in lines:
            q.execute("SELECT name_en, pieces_per_pack, pieces_per_box FROM products_catalog WHERE sku=%s", (sku,)); name, ppp, ppb = q.fetchone()
            val = round(qty * price, 3) if price is not None else None
            q.execute("""INSERT INTO order_lines (batch_id, branch_name, product, quantity, unit, product_sku, unit_price, price_unit, line_value)
                         VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)""", (b, br, name, qty, unit, sku, price, unit, val))
        return b
    # Oct 2025 (last year) : Kucu 100 pkts 0165 @0.4
    order(KU, date(2025, 10, 15), [("KUCU BARKA", "0165", 100, "Packets", 0.4)])
    # Sep 2026 (previous month)
    order(KU, date(2026, 9, 10), [("KUCU BARKA", "0165", 200, "Packets", 0.45)])
    order(ND, date(2026, 9, 12), [("Salalah", "0131", 40, "Cartons", 4.5)])
    order(WT, date(2026, 9, 20), [("Sohar", "0131", 10, "Cartons", 4.5)])
    order(FL, date(2026, 9, 25), [("Muscat", "0131", 10, "Cartons", 4.5)])
    # Oct 2026 (report month)
    order(KU, date(2026, 10, 2), [("KUCU BARKA", "0165", 300, "Packets", 0.45), ("KUCU ALKWAIR OLD", "0168", 50, "Packets", 0.3)])   # 135 + 15
    order(KU, date(2026, 10, 9), [("KUCU BARKA", "0165", 200, "Packets", 0.45)])                                                     # 90
    order(ND, date(2026, 10, 14), [("Salalah", "0131", 20, "Cartons", 4.5)])                                                          # 90  (-50%)
    order(FL, date(2026, 10, 16), [("Muscat", "0131", 12, "Cartons", 4.5), ("Muscat", "0130", 5, "Cartons", None)])                  # 54 + unpriced
    order(YM, date(2026, 10, 20), [("Bawshar", "0122", 10, "Cartons", 3.2)])                                                          # 32 (new customer)
    q.execute("UPDATE order_batches SET status='cancelled' WHERE id = %s", (order(FL, date(2026, 10, 30), [("Muscat", "0131", 99, "Cartons", 4.5)]),))
    # Nov 2026 (for scheduler)
    order(KU, date(2026, 11, 5), [("KUCU BARKA", "0165", 100, "Packets", 0.45)])
    # conversations: 3 customer turns in October, staff replies after 10, 20 min; one unanswered
    def msg(chat, staff, name, t, mid):
        q.execute("INSERT INTO group_messages (chat_id, message_id, sender_name, is_staff, body, created_at) VALUES (%s,%s,%s,%s,'x',%s)", (chat, mid, name, staff, t))
    t0 = datetime(2026, 10, 5, 9, 0, tzinfo=MCT)
    msg("444@g.us", False, "Diaan", t0, "a1"); msg("444@g.us", False, "Diaan", t0 + timedelta(minutes=2), "a2"); msg("444@g.us", True, "FDC Bot", t0 + timedelta(minutes=3), "a3"); msg("444@g.us", True, "FDC Simbu", t0 + timedelta(minutes=10), "a4")
    msg("111@g.us", False, "Helmi", t0, "b1"); msg("111@g.us", True, "FDC Omar", t0 + timedelta(minutes=20), "b2")
    msg("222@g.us", False, "ND", t0, "c1")
    # issues
    for typ, cat, prod, sev, st in (("complaint", "quality", "Potato Bun 4pcs", "high", "open"), ("complaint", "delivery", "", "medium", "resolved"),
                                    ("inquiry", "price", "", "low", "escalated"), ("inquiry", "product_info", "", "low", "answered_by_bot")):
        q.execute("""INSERT INTO customer_issues (customer_id, chat_id, issue_type, category, product, severity, status, created_at)
                     VALUES (%s,'555@g.us',%s,%s,%s,%s,%s,'2026-10-21 10:00+04')""", (YM, typ, cat, prod, sev, st))
    # samples, expenses, pending confirmations
    q.execute("INSERT INTO sample_deliveries (customer_name, rep_name, product_name, qty_free, delivery_date, status, po_value) VALUES ('Yummies','Omar','Potato Bun',5,'2026-10-03','CONVERTED_PO',32), ('ND Burg','Omar','Brioche',5,'2026-10-04','PENDING',0)")
    q.execute("INSERT INTO expenses_log (rep_id, rep_name, expense_type, amount, created_at) VALUES (%s,'Omar','fuel',25.5,'2026-10-10')", (omar,))
    q.execute("""INSERT INTO pending_order_confirmations (customer_id, chat_id, proposal, status, resolved_by, created_at, resolved_at)
                 VALUES (%s,'222@g.us','{"ambiguity":"interpretation"}','approved','customer:ND','2026-10-14 10:00+04','2026-10-14 10:12+04'),
                        (%s,'444@g.us','{"ambiguity":"availability"}','approved','rep-link','2026-10-08 20:00+04','2026-10-08 20:30+04')""", (ND, KU))

    # ---------- generate October 2026 ----------
    check("report pages need login", TestClient(m.app).get("/api/reports").status_code == 401)
    r = c.post("/api/reports/generate", json={"kind": "month", "year": 2026, "index": 10}).json()
    rid = r["id"]
    conn = m.get_db_connection(); cur = conn.cursor(); cur.execute("SELECT metrics, html FROM management_reports WHERE id=%s", (rid,)); row = cur.fetchone(); conn.close()
    M, html = row["metrics"], row["html"]
    k = M["kpis"]
    # independent expectations
    exp_value = 135 + 15 + 90 + 90 + 54 + 32              # 416 (Fletcher 0130 unpriced, cancelled order excluded)
    exp_pieces = 300*3 + 50*2 + 200*3 + 20*72 + 12*72 + 5*72 + 10*128   # 0165:3/pk, 0168:2/pk, 0131:72/ctn, 0130:72/ctn, 0122:128/ctn
    check(f"value = {exp_value} OMR (cancelled order excluded, unpriced line not counted)", abs(k["value"]["current"] - exp_value) < 0.001)
    check(f"pieces = {exp_pieces:,} (packets + cartons in one unit)", k["pieces"]["current"] == exp_pieces)
    exp_kg = (900*95 + 100*160 + 600*95 + (1440+864)*65 + 360*65 + 1280*65) / 1000
    check(f"kg = {exp_kg:.1f}", abs(k["kg"]["current"] - round(exp_kg, 1)) < 0.11)
    check("orders = 5 active batches, customers = 4", k["orders"]["current"] == 5 and k["customers"]["current"] == 4)
    prev_value = 90 + 180 + 45 + 45
    check(f"vs previous month: {exp_value} vs {prev_value} -> {100*(exp_value-prev_value)/prev_value:.1f}%", k["value"]["vs_previous_pct"] == round(100*(exp_value-prev_value)/prev_value, 1))
    check("vs last year (Oct 2025 = 40 OMR) computed", k["value"]["last_year"] == 40 and k["value"]["vs_last_year_pct"] == round(100*(exp_value-40)/40, 1))
    S = M["sales"]
    check("top customer = Kucu (240 OMR)", S["by_customer"][0]["customer"] == "Kucu" and S["by_customer"][0]["value"] == 240)
    check("priced share < 100% flagged (one unpriced line)", M["data_notes"]["priced_share"] < 100)
    C = M["customers"]
    check("new customer detected: Yummies", C["new"] == ["Yummies"])
    check("lost customer detected: Fletcher Waleed", [x["customer"] for x in C["lost"]] == ["Fletcher Waleed"])
    check("declining customer detected: ND Burg (-50%)", [(x["customer"], x["change_pct"]) for x in C["declining"]] == [("ND Burg", -50.0)])
    R = M["responsiveness"]
    check("response time: median 15 min (10 & 20), bot reply ignored, 1 unanswered", R["median_min"] == 15 and R["unanswered_24h"] == 1 and R["turns"] == 2)
    T = {x["rep"]: x for x in M["team"]}
    check("team: Simbu value 240 vs target 200 -> 120%", T["Simbu"]["value"] == 240 and T["Simbu"]["achievement_pct"] == 120.0)
    check("team: Omar samples 1/2 converted, expenses 25.5", T["Omar"]["samples"] == 2 and T["Omar"]["samples_converted"] == 1 and T["Omar"]["expenses"] == 25.5)
    check("unassigned customers grouped separately", "غير مرتبط بمندوب" in T or not any(x["customer"] == "Fletcher Waleed" for x in S["by_customer"]))
    Q = M["quality"]
    pb = Q["complaints_by_product"][0]
    check("complaint rate per 10,000 pieces for Potato Bun 4pcs (1 / 1,280 pcs = 7.81)", pb["product"] == "Potato Bun 4pcs" and pb["per_10k_pieces"] == 7.81)
    check("inquiries: 1 answered by bot, 1 escalated", Q["inquiries_answered_by_bot"] == 1 and Q["inquiries_escalated"] == 1)
    O = M["operations"]
    check("confirmations: 2 approved, median 21 min, 1 availability", O["confirmations_approved"] == 2 and O["median_minutes_to_confirm"] == 21 and O["confirmations_availability"] == 1)
    check("AI received only computed metrics (JSON), incl. Kucu totals", NARR_INPUT and '"customer": "Kucu"' in NARR_INPUT[-1] and "METRICS JSON" in NARR_INPUT[-1])
    check("HTML: all 6 sections + headline + no None/nan leaks", all(h in html for h in ("أبرز الإنجازات", "المبيعات والطلبيات", "صحة قاعدة العملاء", "أداء فريق المبيعات", "الجودة وملاحظات العملاء", "التوصيات"))
          and "نمو قوي في أكتوبر" in html and "DC Mono" in html and not re.search(r">\s*(None|nan)\s*<", html))
    open(OUT, "w", encoding="utf-8").write(html)
    v = c.get(f"/api/reports/{rid}/view")
    check("view endpoint serves the report", v.status_code == 200 and "<svg" in v.text)
    x = c.get(f"/api/reports/{rid}/excel")
    wb = openpyxl.load_workbook(io.BytesIO(x.content))
    check("Excel: 6 sheets incl. customers & products", x.status_code == 200 and len(wb.sheetnames) == 6 and wb["العملاء"].max_row == 5)
    for kind, idx in (("quarter", 3), ("quarter", 4), ("year", 2026)):
        rr = c.post("/api/reports/generate", json={"kind": kind, "year": 2026 if kind != "year" else idx, "index": idx if kind == "quarter" else 1})
        check(f"{kind} report generates ({kind} {idx})", rr.status_code == 200)
    check("future period rejected", c.post("/api/reports/generate", json={"kind": "month", "year": 2027, "index": 6}).status_code == 400)

    # ---------- scheduler ----------
    order_engine.now_local = lambda: datetime(2026, 12, 1, 8, 0, tzinfo=MCT)
    sent.clear()
    asyncio.run(m.run_scheduled_reports())
    lst = c.get("/api/reports").json()
    auto = [x for x in lst if x["source"] == "auto"]
    check("1 Dec 08:00 -> November report auto-generated", len(auto) == 1 and auto[0]["period_start"] == "2026-11-01")
    check("summary + link sent to admin on WhatsApp", sent and sent[0]["to"] == "96895555555" and "/api/reports/" in sent[0]["text"] and "Monthly Sales & Operations Report — November 2026" in sent[0]["text"])
    print("   ", sent[0]["text"].replace("\n", " | ")[:300])
    asyncio.run(m.run_scheduled_reports())
    check("not duplicated on the next scheduler tick", len([x for x in c.get("/api/reports").json() if x["source"] == "auto"]) == 1)
    order_engine.now_local = lambda: datetime(2027, 1, 1, 9, 0, tzinfo=MCT)
    asyncio.run(m.run_scheduled_reports())
    kinds = sorted(x["period_kind"] for x in c.get("/api/reports").json() if x["source"] == "auto" and x["period_start"] >= "2026-01-01")
    check("1 Jan -> December monthly + Q4 + annual 2026", kinds.count("month") == 2 and "quarter" in kinds and "year" in kinds)
    order_engine.now_local = lambda: datetime(2027, 1, 2, 9, 0, tzinfo=MCT)
    n_before = len(c.get("/api/reports").json()); asyncio.run(m.run_scheduled_reports())
    check("no reports on other days", len(c.get("/api/reports").json()) == n_before)

print(f"\n{sum(res)}/{len(res)} passed"); sys.exit(0 if all(res) else 1)
