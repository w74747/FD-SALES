"""Silent mode in customer groups + email (Microsoft 365) for data entry and the logistics digest.
Usage: python3 -I test_silent_and_email.py <repo>
"""
import asyncio, base64, importlib.util, io, os, sys
REPO = sys.argv[1]
os.environ.update({"DATABASE_URL": "postgresql://postgres@/fdmail?host=/tmp&port=5433", "APP_SECRET_KEY": "unit-test-secret-key-123456789",
                   "ADMIN_SETUP_TOKEN": "tok", "COOKIE_SECURE": "false", "ANTHROPIC_API_KEY": "test-key",
                   "RAILWAY_PUBLIC_DOMAIN": "fd-sales.up.railway.app",
                   "MS_TENANT_ID": "t", "MS_CLIENT_ID": "c", "MS_CLIENT_SECRET": "s", "MS_SENDER_EMAIL": "orders@food.om"})
import psycopg2, pyotp
a = psycopg2.connect("postgresql://postgres@/postgres?host=/tmp&port=5433"); a.autocommit = True
a.cursor().execute("DROP DATABASE IF EXISTS fdmail"); a.cursor().execute("CREATE DATABASE fdmail"); a.close()
sys.path.insert(0, REPO)
spec = importlib.util.spec_from_file_location("m", os.path.join(REPO, "main.py")); m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
import order_engine as oe
from datetime import datetime
oe.now_local = lambda: datetime(2026, 12, 6, 9, 0, tzinfo=oe.BUSINESS_TZ)
m.start_whatsapp_service = lambda: None
import ai_client, security, mailer
from fastapi.testclient import TestClient

sent = []
async def fake_send(to, text): sent.append({"to": to, "text": text}); return True
m.send_whatsapp_direct = fake_send
DOCS = []
async def fake_doc(to, caption, data, name): DOCS.append({"to": to, "data": data, "name": name}); return True
m.send_whatsapp_document = fake_doc
MAILS, MAIL_FAIL = [], {"n": 0}
async def fake_mail(recipients, subject, html, attachments=None):
    if MAIL_FAIL["n"] > 0:
        MAIL_FAIL["n"] -= 1
        raise RuntimeError("Graph sendMail 503: try later")
    MAILS.append({"to": recipients, "subject": subject, "html": html, "attachments": attachments or []})
mailer.send_now = fake_mail
SCRIPT = {}
async def fake_ai(system, content, tool, use_vision=False, max_tokens=2000, **kw):
    prompt = "\n".join(c["text"] for c in content if c["type"] == "text")
    latest = prompt.split('"""')[-2].strip() if '"""' in prompt else ""
    return SCRIPT.get(latest, {"kind": "not_order", "lines": [], "confidence": 0.9, "needs_confirmation": False, "ambiguity": "none", "customer_language": "ar"})
ai_client.call_tool = fake_ai

res = []
def check(label, cond):
    res.append(bool(cond)); print(("PASS " if cond else "FAIL ") + label)
H = {"X-Internal-Token": security.INTERNAL_API_TOKEN}
LOG, DE, ADMIN = "120363999888777666@g.us", "120363555444333222@g.us", "96899999999"
def wh(c, chat, sender, text, mid, **kw):
    r = c.post("/api/whatsapp/webhook", headers=H, json={"chat_id": chat, "sender_phone": "+96890000001", "sender_name": sender,
               "message_text": text, "message_id": mid, **kw})
    assert r.status_code == 200, r.text
    return r.json()
to = lambda r, chat: [x.get("text") for x in r.get("actions", []) if x["to"] == chat and x.get("text")]
def order(qty, branch, said="", conf=0.95, date="2026-12-07", **extra):
    return {"kind": "new_order", "delivery_date": date, "lines": [{"branch": branch, "branch_as_written": said, "product": "Brioche Bun", "quantity": qty, "unit": "Cartons"}],
            "confidence": conf, "needs_confirmation": False, "ambiguity": "none", "customer_language": "ar", **extra}

with TestClient(m.app) as c:
    c.post("/api/auth/2fa/setup", json={"setup_token": "tok"})
    conn = m.get_db_connection(); cur = conn.cursor(); cur.execute("SELECT totp_secret FROM system_auth"); s = cur.fetchone()["totp_secret"]; conn.close()
    c.post("/api/auth/2fa/verify", json={"code": pyotp.TOTP(s).now()})
    c.post("/api/system/logistics-group", json={"group_id": LOG})
    c.post("/api/system/assistant-settings", json={"admin_alert_phone": ADMIN, "auto_reply_enabled": True, "auto_reports_enabled": False})
    c.post("/api/system/order-routing", json={"data_entry_target": DE})
    check("silent mode is ON by default", c.get("/api/system/order-routing").json()["group_silent"] is True)
    G = "5" * 22 + "@g.us"
    cid = c.post("/api/customers", json={"company_name": "Kucu", "phone": "968", "whatsapp_group_id": G}).json()["id"]
    for b in ("KUCU MUSCAT", "KUCU SOHAR"):
        c.post("/api/customers/branches", json={"customer_id": cid, "branch_name": b, "location_url": "", "city": b.split()[-1].title()})

    # -------- silent mode --------
    print("\n-- silent groups --")
    SCRIPT["20 كرتون للفرع اللي في الخوير"] = order(20, "KUCU MUSCAT", "الخوير", conf=0.55, needs_confirmation=True, ambiguity="interpretation",
                                                    clarification_question="هل تقصدون فرع KUCU MUSCAT؟")
    r = wh(c, G, "Kucu", "20 كرتون للفرع اللي في الخوير", "S1")
    check("unsure order -> NOTHING written in the customer group", not to(r, G))
    de = to(r, DE)
    check("... order sent to data entry with 'Please check' + customer's own words", de and "Please check" in de[0]
          and "not fully sure" in de[0] and "Customer wrote: «20 كرتون للفرع اللي في الخوير»" in de[0])
    print("   ", de[0].replace("\n", "\n    "))
    check("... and no rep/admin approval alert (data entry reviews instead)", not to(r, ADMIN))
    SCRIPT["10 ctn al mouj"] = order(10, "Al Mouj", "al mouj", conf=0.95, date="2026-12-08")
    r = wh(c, G, "Kucu", "10 ctn al mouj", "S2")
    de = to(r, DE)
    check("unknown branch -> flagged 'branch not recognised (al mouj)', no group message", de and "branch not recognised (al mouj)" in de[0] and not to(r, G))
    conn = m.get_db_connection(); cur = conn.cursor(); cur.execute("SELECT branch_name FROM customer_branches WHERE customer_id = %s", (cid,))
    names = [x["branch_name"] for x in cur.fetchall()]; conn.close()
    check("unknown branch NOT auto-registered as a new branch", sorted(names) == ["KUCU MUSCAT", "KUCU SOHAR"])
    SCRIPT["15 ctn muscat"] = order(15, "KUCU MUSCAT", "muscat", date="2026-12-09")
    r = wh(c, G, "Kucu", "15 ctn muscat", "S3")
    check("clear order -> data entry without any review note", to(r, DE) and "Please check" not in to(r, DE)[0])
    SCRIPT["الخبز امس كان ناشف"] = {"kind": "complaint", "lines": [], "confidence": 0.9, "needs_confirmation": False, "ambiguity": "none",
                                    "customer_language": "ar", "issue_category": "freshness", "issue_product": "Brioche", "issue_severity": "medium",
                                    "issue_summary": "bread was dry"}
    r = wh(c, G, "Kucu", "الخبز امس كان ناشف", "S4")
    check("complaint -> no reply in the group, alert to admin only", not to(r, G) and to(r, ADMIN))

    # -------- email --------
    print("\n-- email --")
    bad = c.post("/api/system/email-settings", json={"logistics_emails": "logistics@food.om, not-an-email", "data_entry_emails": ""})
    check("invalid email address refused", bad.status_code == 400)
    c.post("/api/system/email-settings", json={"logistics_emails": "logistics@food.om; planner@food.om", "data_entry_emails": "dataentry@food.om"})
    st = c.get("/api/system/email-settings").json()
    check("email settings saved + Microsoft Graph detected", st["method"] == "graph" and st["logistics_emails"] == "logistics@food.om, planner@food.om" and st["sender"] == "orders@food.om")
    SCRIPT["8 ctn sohar"] = order(8, "KUCU SOHAR", "sohar", date="2026-12-10")
    wh(c, G, "Kucu", "8 ctn sohar", "S5")
    asyncio.run(mailer.flush(m.get_db_connection))
    em = [x for x in MAILS if x["to"] == ["dataentry@food.om"]]
    check("data entry gets an email copy of the new order (FD ref, customer, lines)", em and "FD-" in em[-1]["subject"] and "Kucu" in em[-1]["subject"]
          and "KUCU SOHAR" in em[-1]["html"] and "Brioche Bun" in em[-1]["html"])
    subs = sorted(c.get("/api/orders/submissions").json(), key=lambda x: x["id"])
    for i, sb in enumerate(subs):
        wh(c, DE, "Data Entry", f"BKLSO-2026010{i} approved", f"D{i}", quoted_message_id="q", quoted_text=f"Ref: FD-{sb['id']}")
    pv = c.get("/api/orders/logistics-digest.pdf")
    check("PDF preview of the coming digest", pv.status_code == 200 and pv.content.startswith(b"%PDF") and len(pv.content) > 20000)
    dg = c.get("/api/orders/logistics-digest").json()
    check("digest settings: PDF on and in English by default", dg["pdf"] is True and dg["pdf_language"] == "en")
    MAILS.clear(); sent.clear(); DOCS.clear()
    r = c.post("/api/orders/logistics-digest/send").json()
    check("logistics WhatsApp gets the summary text THEN a PDF file", any(x["to"] == LOG for x in sent)
          and DOCS and DOCS[0]["to"] == LOG and DOCS[0]["data"].startswith(b"%PDF") and DOCS[0]["name"].startswith("FDC_Approved_Orders_"))
    import pypdf
    txt = "".join(p_.extract_text() for p_ in pypdf.PdfReader(io.BytesIO(DOCS[0]["data"])).pages)
    check("PDF contains customer, order numbers and order lines", "Kucu" in txt and "BKLSO-20260100" in txt and "Brioche Bun" in txt and "Al Mouj" in txt)
    pages = pypdf.PdfReader(io.BytesIO(DOCS[0]["data"])).pages
    check("PDF: summary on page 1, then one page per customer", len(pages) == 2 and "Summary" in pages[0].extract_text()
          and "Approved Orders" in pages[0].extract_text() and "Kucu" in pages[1].extract_text() and "Brioche Bun" not in pages[0].extract_text())
    lm = [x for x in MAILS if "logistics@food.om" in x["to"]]
    check("digest 'send now' -> WhatsApp summary AND one email to both logistics addresses",
          r["status"] == "SENT" and any(x["to"] == LOG for x in sent) and len(lm) == 1 and lm[0]["to"] == ["logistics@food.om", "planner@food.om"])
    check("email has the summary table, the delivery-plan note and order details",
          "BKLSO-20260100" in lm[0]["html"] and "delivery plan" in lm[0]["html"] and "Order details" in lm[0]["html"] and "Al Mouj" in lm[0]["html"])
    import openpyxl
    att = lm[0]["attachments"][0]
    wb = openpyxl.load_workbook(io.BytesIO(base64.b64decode(att["b64"])))
    rows = list(wb.active.iter_rows(values_only=True))
    check("Excel attachment with one row per order line", att["name"].endswith(".xlsx") and rows[0][0] == "Customer" and len(rows) == 1 + len(subs))
    # PDF can be switched off
    c.post("/api/orders/logistics-digest/settings", json={"mode": "digest", "times": "16:00", "pdf": False})
    SCRIPT["4 ctn muscat"] = order(4, "KUCU MUSCAT", "muscat", date="2026-12-13")
    wh(c, G, "Kucu", "4 ctn muscat", "S7")
    sb = max(c.get("/api/orders/submissions").json(), key=lambda x: x["id"])
    wh(c, DE, "Data Entry", "BKLSO-20260150 approved", "D8", quoted_message_id="q", quoted_text=f"Ref: FD-{sb['id']}")
    DOCS.clear(); sent.clear()
    c.post("/api/orders/logistics-digest/send")
    check("PDF switched off -> text summary only", any(x["to"] == LOG for x in sent) and not DOCS)
    c.post("/api/orders/logistics-digest/settings", json={"mode": "digest", "times": "16:00", "pdf": True})
    # email-only logistics (no WhatsApp target)
    conn = m.get_db_connection(); cur = conn.cursor()
    cur.execute("UPDATE system_config SET key_value = '' WHERE key_name = 'logistics_group_id'"); conn.commit(); conn.close()
    SCRIPT["5 ctn muscat"] = order(5, "KUCU MUSCAT", "muscat", date="2026-12-11")
    r = wh(c, G, "Kucu", "5 ctn muscat", "S6")
    sb = max(c.get("/api/orders/submissions").json(), key=lambda x: x["id"])
    wh(c, DE, "Data Entry", "BKLSO-20260199 approved", "D9", quoted_message_id="q", quoted_text=f"Ref: FD-{sb['id']}")
    MAILS.clear(); sent.clear()
    r = c.post("/api/orders/logistics-digest/send").json()
    check("logistics by email only (no WhatsApp destination) works", r["status"] == "SENT" and not sent and any("BKLSO-20260199" in x["html"] for x in MAILS))
    # retry
    conn = m.get_db_connection(); cur = conn.cursor()
    mailer.queue(cur, ["x@food.om"], "retry test", "<p>x</p>"); conn.commit(); conn.close()
    MAIL_FAIL["n"] = 1
    asyncio.run(mailer.flush(m.get_db_connection))
    conn = m.get_db_connection(); cur = conn.cursor(); cur.execute("SELECT status, attempts FROM email_outbox WHERE subject = 'retry test'"); r1 = dict(cur.fetchone()); conn.close()
    asyncio.run(mailer.flush(m.get_db_connection))
    conn = m.get_db_connection(); cur = conn.cursor(); cur.execute("SELECT status FROM email_outbox WHERE subject = 'retry test'"); r2 = cur.fetchone()["status"]; conn.close()
    check("failed email stays queued and is sent on the next run", r1["status"] == "queued" and r1["attempts"] == 1 and r2 == "sent")
    t = c.post("/api/system/email-test", json={"to": "me@food.om"})
    check("test email endpoint", t.status_code == 200 and MAILS[-1]["to"] == ["me@food.om"])

    # -------- silent off -> old behaviour --------
    c.post("/api/system/order-routing", json={"data_entry_target": DE, "group_silent": False})
    SCRIPT["30 ctn?"] = order(30, "KUCU MUSCAT", "", conf=0.5, needs_confirmation=True, ambiguity="interpretation",
                              clarification_question="هل تقصدون 30 كرتون لفرع KUCU MUSCAT؟", date="2026-12-12")
    r = wh(c, G, "Kucu", "30 ctn?", "S9")
    check("silent mode OFF -> bot asks in the group as before", to(r, G) and "هل تقصدون" in to(r, G)[0])

print(f"\n{sum(res)}/{len(res)} passed")
sys.exit(0 if all(res) else 1)
