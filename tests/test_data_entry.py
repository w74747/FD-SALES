"""Data-entry -> finance approval -> logistics flow.
Usage: python3 -I test_data_entry.py <repo>
"""
import importlib.util, os, re, sys
REPO = sys.argv[1]
os.environ.update({"DATABASE_URL": "postgresql://postgres@/fdentry?host=/tmp&port=5433", "APP_SECRET_KEY": "unit-test-secret-key-123456789",
                   "ADMIN_SETUP_TOKEN": "tok", "COOKIE_SECURE": "false", "ANTHROPIC_API_KEY": "test-key",
                   "RAILWAY_PUBLIC_DOMAIN": "fd-sales.up.railway.app"})
import psycopg2, pyotp
a = psycopg2.connect("postgresql://postgres@/postgres?host=/tmp&port=5433"); a.autocommit = True
a.cursor().execute("DROP DATABASE IF EXISTS fdentry"); a.cursor().execute("CREATE DATABASE fdentry"); a.close()
sys.path.insert(0, REPO)
spec = importlib.util.spec_from_file_location("m", os.path.join(REPO, "main.py")); m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
import order_engine as _oe
from datetime import datetime as _dt
_oe.now_local = lambda: _dt(2026, 11, 19, 9, 0, tzinfo=_oe.BUSINESS_TZ)  # الاختبار مكتوب بتواريخ أوائل ديسمبر
m.start_whatsapp_service = lambda: None
import ai_client, security
from fastapi.testclient import TestClient

sent = []
async def fake_send(to, text): sent.append({"to": to, "text": text}); return True
m.send_whatsapp_direct = fake_send
SCRIPT = {}
async def fake_ai(system, content, tool, use_vision=False, max_tokens=2000, **kw):
    latest = [c for c in content if c["type"] == "text"][-1]["text"].split('"""')[-2].strip()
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
to = lambda r, chat: [x["text"] for x in r.get("actions", []) if x["to"] == chat]
ref = lambda text: re.search(r"FD-\d+", text).group(0)
def order(qty, branch="Salalah Branch", date="2026-12-01", kind="new_order"):
    return {"kind": kind, "delivery_date": date, "lines": [{"branch": branch, "product": "Brioche Bun", "quantity": qty, "unit": "Cartons"}],
            "confidence": 0.95, "needs_confirmation": False, "ambiguity": "none", "customer_language": "ar"}

with TestClient(m.app) as c:
    c.post("/api/auth/2fa/setup", json={"setup_token": "tok"})
    conn = m.get_db_connection(); cur = conn.cursor(); cur.execute("SELECT totp_secret FROM system_auth"); s = cur.fetchone()["totp_secret"]; conn.close()
    c.post("/api/auth/2fa/verify", json={"code": pyotp.TOTP(s).now()})
    c.post("/api/system/logistics-group", json={"group_id": LOG})
    c.post("/api/system/assistant-settings", json={"admin_alert_phone": ADMIN, "auto_reply_enabled": False, "auto_reports_enabled": False})
    def customer(name, group):
        cid = c.post("/api/customers", json={"company_name": name, "brand_name": "", "phone": "968", "whatsapp_group_id": group}).json()["id"]
        c.post("/api/customers/branches", json={"customer_id": cid, "branch_name": "Salalah Branch", "location_url": ""})
        return cid
    G1, G2 = "1" * 22 + "@g.us", "2" * 22 + "@g.us"
    customer("Fletcher Burger", G1); customer("ND Burg", G2)

    # 0) disabled -> old behaviour
    SCRIPT["10 كرتون"] = order(10, date="2026-11-30")
    r = wh(c, G1, "Helmi", "10 كرتون", "A0")
    check("data entry not set -> order goes straight to logistics (unchanged behaviour)", to(r, LOG) and "NEW ORDER" in to(r, LOG)[0])

    # enable
    bad = c.post("/api/system/order-routing", json={"data_entry_target": "12"})
    check("invalid data-entry number rejected", bad.status_code == 400)
    ok = c.post("/api/system/order-routing", json={"data_entry_target": DE, "data_entry_language": "ar", "group_silent": False}).json()
    c.post("/api/orders/logistics-digest/settings", json={"mode": "immediate", "times": "16:00"})
    c.post("/api/system/assistant-settings", json={"admin_alert_phone": ADMIN, "admin_language": "ar", "auto_reply_enabled": False, "auto_reports_enabled": False})
    check("data-entry group saved", ok["data_entry_target"] == DE and c.get("/api/system/order-routing").json()["data_entry_target"] == DE)

    # 1) new order -> data entry only
    SCRIPT["18 كرتون لصلالة"] = order(18)
    r = wh(c, G1, "Helmi", "18 كرتون لصلالة", "A1")
    de = to(r, DE)
    check("new order goes to DATA ENTRY, not logistics", de and not to(r, LOG))
    check("Arabic data-entry message (language = ar)", "طلب جديد" in de[0] and "التسليم" in de[0] and "FD-" in de[0] and "18 Cartons" in de[0] and "ردّ على هذه الرسالة" in de[0])
    print("   ", de[0].replace("\n", "\n    "))
    ref1, msg1 = ref(de[0]), de[0]

    # 2) second customer order
    SCRIPT["25 ctn"] = order(25)
    r = wh(c, G2, "ND", "25 ctn", "B1")
    ref2, msg2 = ref(to(r, DE)[0]), to(r, DE)[0]
    check("second order gets its own ref", ref1 != ref2)

    # 3) data entry replies with number only (entered)
    r = wh(c, DE, "Data Entry", "١٠٢٣٤", "D1", quoted_message_id="x1", quoted_text=msg1)
    check("reply with order number (Arabic digits) -> recorded, waiting for finance", to(r, DE) and "10234" in to(r, DE)[0] and "بانتظار اعتماد المالية" in to(r, DE)[0] and not to(r, LOG))

    # 4) finance approves the SECOND order first (out of order), number + approval together
    r = wh(c, DE, "Data Entry", "SO-5678 معتمد", "D2", quoted_message_id="x2", quoted_text=msg2)
    lg = to(r, LOG)
    check("out-of-order: reply on 2nd order message approves the 2nd order", lg and "ND Burg" in lg[0] and "SO-5678" in lg[0] and "APPROVED" in lg[0])
    print("   ", lg[0].replace("\n", "\n    "))

    # 5) later reply on the OLD message: "معتمد" without number uses the stored 10234
    r = wh(c, DE, "Data Entry", "معتمد", "D3", quoted_message_id="x1", quoted_text=msg1)
    lg = to(r, LOG)
    check("late reply on older message -> 1st order to logistics with its stored number", lg and "Fletcher Burger" in lg[0] and "10234" in lg[0] and "NEW ORDER" in lg[0])
    r = wh(c, DE, "Data Entry", "معتمد", "D3b", quoted_message_id="x1", quoted_text=msg1)
    check("repeat approval -> 'already approved', no duplicate to logistics", not to(r, LOG) and "مسبقاً" in to(r, DE)[0])

    # 6) customer addition after approval -> update to data entry with order number
    SCRIPT["زيدوا 5"] = order(5, kind="addition")
    r = wh(c, G1, "Helmi", "زيدوا 5", "A2")
    de = to(r, DE)
    check("addition after approval -> update (Arabic) to data entry with order no, nothing to logistics", de and "تحديث طلب" in de[0] and "10234" in de[0] and "18 → 23" in de[0] and not to(r, LOG))
    upd = de[0]
    r = wh(c, DE, "Data Entry", "تم الاعتماد", "D4", quoted_message_id="x3", quoted_text=upd)
    lg = to(r, LOG)
    check("approve update -> logistics gets ORDER UPDATE (18 → 23) with order no", lg and "ORDER UPDATE" in lg[0] and "18 → 23" in lg[0] and "10234" in lg[0])

    # 7) approval without number and none stored -> asks for number
    SCRIPT["40"] = order(40, date="2026-12-02")
    r = wh(c, G2, "ND", "40", "B2")
    msg3 = to(r, DE)[0]
    r = wh(c, DE, "Data Entry", "معتمد", "D5", quoted_message_id="x4", quoted_text=msg3)
    check("approval with no order number -> bot asks for the number", not to(r, LOG) and "رقم الطلب" in to(r, DE)[0])

    # 8) unquoted reply while one order open -> accepted
    r = wh(c, DE, "Data Entry", "7777 معتمد", "D6")
    check("unquoted reply with exactly one open order -> applied to it", to(r, LOG) and "7777" in to(r, LOG)[0])

    # 9) two open + unquoted -> ask to reply on the message
    SCRIPT["ا 3"] = order(3, date="2026-12-03"); SCRIPT["ب 4"] = order(4, date="2026-12-03")
    ra = wh(c, G1, "Helmi", "ا 3", "A3"); rb = wh(c, G2, "ND", "ب 4", "B3")
    msgA, msgB = to(ra, DE)[0], to(rb, DE)[0]
    r = wh(c, DE, "Data Entry", "8888 معتمد", "D7")
    check("unquoted reply with 2 open orders -> asks to reply on the order message, sends nothing", not to(r, LOG) and "الرد على رسالة الطلب" in to(r, DE)[0])
    r = wh(c, DE, "Data Entry", "شكراً", "D8")
    check("chit-chat in data-entry chat is ignored", r["status"] == "DATA_ENTRY_IGNORED" and not r["actions"])
    # النقاش في المجموعة حتى لو كان رداً على رسالة الطلب: صمت تام
    for i, txt in enumerate(["Do you have price list", "Can we deliver 500 pcs tomorrow morning instead of evening?",
                             "هل الطلب معتمد؟", "please check with the customer about the 12 cartons before entering it ok"]):
        r = wh(c, DE, "FD Mosim", txt, f"D8q{i}", quoted_text=msgA)
        check(f"discussion replying to an order message is ignored silently: «{txt[:30]}»",
              r["status"] == "DATA_ENTRY_IGNORED" and not r["actions"])

    # 10) finance rejects -> admin alerted, nothing to logistics
    r = wh(c, DE, "Data Entry", "غير معتمد - رصيد العميل متجاوز", "D9", quoted_message_id="x5", quoted_text=msgB)
    check("'غير معتمد' is a rejection, not an approval", not to(r, LOG))
    check("rejection alerts admin with reason", to(r, ADMIN) and "رصيد العميل" in to(r, ADMIN)[0])

    # 11) two updates before approval; newer approved first, older later -> superseded
    SCRIPT["خلوها 6"] = order(6, date="2026-12-03", kind="modification")
    r = wh(c, G1, "Helmi", "خلوها 6", "A4")
    msgA2 = to(r, DE)[0]
    r = wh(c, DE, "Data Entry", "9001 معتمد", "D10", quoted_message_id="x6", quoted_text=msgA2)
    check("newest version approved -> logistics gets the full current order (6)", to(r, LOG) and "6 Cartons" in to(r, LOG)[0] and "NEW ORDER" in to(r, LOG)[0])
    r = wh(c, DE, "Data Entry", "معتمد", "D11", quoted_message_id="x7", quoted_text=msgA)
    check("older version approved afterwards -> marked superseded, logistics not sent old qty", not to(r, LOG) and "لا حاجة" in to(r, DE)[0])

    # 12) cancellation of an order logistics already has -> immediate hold + data entry confirms
    SCRIPT["الغوا طلب صلالة"] = {"kind": "cancellation", "delivery_date": "2026-12-01", "lines": [], "confidence": 0.95,
                                 "needs_confirmation": False, "ambiguity": "none", "customer_language": "ar"}
    r = wh(c, G1, "Helmi", "الغوا طلب صلالة", "A5")
    check("cancel of dispatched order -> logistics told to HOLD immediately", to(r, LOG) and "CANCELLED" in to(r, LOG)[0])
    check("... and data entry asked to cancel in the system (entry-specific wording)", to(r, DE) and "إلغاء طلب" in to(r, DE)[0] and "10234" in to(r, DE)[0] and "إلغاؤه في النظام" in to(r, DE)[0])
    r = wh(c, DE, "Data Entry", "تم", "D12", quoted_message_id="x8", quoted_text=to(r, DE)[0])
    check("data entry 'تم' confirms cancel; no duplicate cancel to logistics", not to(r, LOG) and "تأكيد الإلغاء" in to(r, DE)[0])

    # 13) dashboard fallback
    SCRIPT["12"] = order(12, date="2026-12-05")
    r = wh(c, G2, "ND", "12", "B4")
    sid = int(ref(to(r, DE)[0])[3:])
    subs = c.get("/api/orders/submissions").json()
    check("dashboard lists open submission", any(x["id"] == sid and x["status"] == "awaiting" for x in subs))
    bad = c.post(f"/api/orders/submissions/{sid}/approve", json={"erp_order_no": ""})
    check("dashboard approve without order number refused", bad.status_code == 400)
    sent.clear()
    c.post(f"/api/orders/submissions/{sid}/approve", json={"erp_order_no": "WEB-321"})
    check("dashboard approve -> logistics + note in data-entry chat", any(x["to"] == LOG and "WEB-321" in x["text"] for x in sent) and any(x["to"] == DE for x in sent))
    b = [x for x in c.get("/api/orders/batches?days_back=0").json() if x["erp_order_no"] == "WEB-321"]
    check("batches list shows order no + approval status", b and b[0]["approval_status"] == "approved")

    # 14) data entry as a phone number (private chat)
    c.post("/api/system/order-routing", json={"data_entry_target": "+968 9123 4567"})
    check("phone target normalised", c.get("/api/system/order-routing").json()["data_entry_target"] == "96891234567")
    SCRIPT["9"] = order(9, date="2026-12-06")
    r = wh(c, G1, "Helmi", "9", "A6")
    check("order goes to the data-entry phone", to(r, "96891234567"))
    r = c.post("/api/whatsapp/webhook", headers=H, json={"chat_id": "96891234567@s.whatsapp.net", "sender_phone": "+96891234567", "sender_name": "DE",
               "message_text": "4444 معتمد", "message_id": "P1", "quoted_message_id": "q", "quoted_text": to(r, "96891234567")[0]}).json()
    check("reply from the data-entry phone approves -> logistics", to(r, LOG) and "4444" in to(r, LOG)[0])

    # 15) English everywhere (the default) + Arabic customer, rep with own language, new team member
    c.post("/api/system/order-routing", json={"data_entry_target": DE, "data_entry_language": "en"})
    c.post("/api/system/logistics-group", json={"group_id": LOG, "language": "ar"})
    check("logistics language saved", c.get("/api/system/logistics-group").json()["language"] == "ar")
    SCRIPT["7 boxes"] = order(7, date="2026-12-08")
    r = wh(c, G2, "ND", "7 boxes", "B5")
    de = to(r, DE)[0]
    check("English data-entry message in the new layout (|NEW ORDER| title, name on its own line, separator before Ref)",
          de.startswith("|*NEW ORDER* |\n\nND Burg\n") and "reply to this message" in de and "Delivery:" in de
          and "----------------------------------------\nRef: FD-" in de and "For system entry" not in de)
    print("   ", de.replace("\n", "\n    "))
    r = wh(c, DE, "Data Entry", "BKLSO - 202602343", "E1", quoted_message_id="e1", quoted_text=de)
    check("English ack after number", "awaiting finance approval" in to(r, DE)[0] and "BKLSO-202602343" in to(r, DE)[0])
    # التسلسل الفعلي لموظف الإدخال: يرد بـ «approved» على رسالته هو التي فيها رقم الطلب (لا على رسالة الطلب)
    r = wh(c, DE, "Data Entry", "approved", "E2", quoted_message_id="E1", quoted_text="BKLSO - 202602343")
    lg = to(r, LOG)
    check("'approved' replying to own order-number message is linked to the order; logistics gets ARABIC message (its own language)",
          lg and "طلب جديد" in lg[0] and "رقم الطلب:* BKLSO-202602343" in lg[0] and "*معتمد*" in lg[0] and "✅" not in lg[0] and "approved and sent to logistics" in to(r, DE)[0])
    print("   ", lg[0].replace("\n", "\n    "))
    r = wh(c, DE, "Data Entry", "approved", "E3", quoted_message_id="e1", quoted_text=de)
    check("English 'already approved' ack", "already approved" in to(r, DE)[0])

    # team member: create with Arabic, assign to a customer, rejection alert goes in Arabic to the rep
    bad = c.post("/api/reps", json={"name": "X", "region": "", "phone_number": "12"})
    check("add team member: bad phone refused", bad.status_code == 400)
    rep = c.post("/api/reps", json={"name": "Salim", "region": "Muscat", "phone_number": "+968 9777 1111", "language": "ar"}).json()
    check("team member added with auto code", rep.get("employee_code", "").startswith("REP-"))
    check("team member listed with language", any(x["name"] == "Salim" and x["language"] == "ar" for x in c.get("/api/reps").json()))
    G3 = "3" * 22 + "@g.us"
    cid = c.post("/api/customers", json={"company_name": "Kucu", "phone": "968", "whatsapp_group_id": G3, "assigned_rep_id": rep["id"], "language": "ar"}).json()["id"]
    c.post("/api/customers/branches", json={"customer_id": cid, "branch_name": "Salalah Branch", "location_url": ""})
    check("customer language saved", any(x["id"] == cid and x["language"] == "ar" for x in c.get("/api/customers").json()))
    SCRIPT["5 ctn"] = order(5, date="2026-12-09")
    r = wh(c, G3, "Kucu", "5 ctn", "K1")
    r = wh(c, DE, "Data Entry", "rejected - credit limit", "E4", quoted_message_id="e2", quoted_text=to(r, DE)[0])
    check("English 'rejected' -> rep alerted in ARABIC", to(r, "96897771111") and "لم تعتمده المالية" in to(r, "96897771111")[0])
    c.post("/api/reps/%d/update" % rep["id"], json={"name": "Salim", "region": "Muscat", "phone_number": "96897771111", "language": "en"})
    SCRIPT["6 ctn"] = order(6, date="2026-12-10")
    r = wh(c, G3, "Kucu", "6 ctn", "K2")
    r = wh(c, DE, "Data Entry", "not approved", "E5", quoted_message_id="e3", quoted_text=to(r, DE)[0])
    check("rep switched to English -> English alert", to(r, "96897771111") and "Order not approved by finance" in to(r, "96897771111")[0])

    # customer-facing: forced Arabic customer gets Arabic confirmation question even if AI detected English
    SCRIPT["10 ctn?"] = dict(order(10, date="2026-12-11"), confidence=0.5, needs_confirmation=True, ambiguity="interpretation",
                             customer_language="en", clarification_question="")
    r = wh(c, G3, "Kucu", "10 ctn?", "K3")
    check("customer language = ar overrides detected English", to(r, G3) and "هل تقصدون" in to(r, G3)[0])
    check("rep approval alert in rep's language (en)", to(r, "96897771111") and "Order needs your approval" in to(r, "96897771111")[0])

    # reminder language: auto customer -> detected from recent messages
    import order_engine as oe
    conn = m.get_db_connection(); cur = conn.cursor()
    check("auto language: Arabic group detected", oe.recent_customer_language(cur, G1) == "ar")
    check("auto language: English group detected", oe.recent_customer_language(cur, G2) == "en")
    conn.close()

    # واتساب يعيد تسليم نفس الرسالة أحياناً: تُعالج مرة واحدة فقط
    r1 = wh(c, G2, "ND", "thanks a lot", "DUP1")
    r2 = wh(c, G2, "ND", "thanks a lot", "DUP1")
    check("same WhatsApp message delivered twice is processed once", r1["status"] != "DUPLICATE_IGNORED" and r2["status"] == "DUPLICATE_IGNORED")
    r3 = wh(c, G2, "ND", "thanks a lot!!", "DUP1", event_type="MESSAGE_EDITED")
    check("an edit of that message is still processed", r3["status"] != "DUPLICATE_IGNORED")

import order_approval as oa
for raw, want in [("BKLSO - 202602343 معتمد", "BKLSO-202602343"), ("bklso 202602343", "BKLSO-202602343"),
                  ("202602343", "202602343"), ("Approved BKLSO - 202602343 16/11/2026", "BKLSO-202602343")]:
    check(f"order number parsed: {raw!r} -> {want}", oa._parse(raw)["erp"] == want)
print(f"\n{sum(res)}/{len(res)} passed")
sys.exit(0 if all(res) else 1)
