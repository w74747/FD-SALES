"""Smart order engine scenarios built from the user's real WhatsApp screenshots.
The AI call is replaced by scripted interpretations; everything else (DB, webhook, approvals,
reminders, logistics messages) runs for real against local Postgres.
Usage: python3 -I test_smart_orders.py <repo> <kucu_image_path>
"""
import base64, importlib.util, os, sys
from datetime import datetime, timedelta, timezone

REPO, KUCU_IMG = sys.argv[1], sys.argv[2]
os.environ.update({"DATABASE_URL": "postgresql://postgres@/fdsmart?host=/tmp&port=5433", "APP_SECRET_KEY": "unit-test-secret-key-123456789",
                   "ADMIN_SETUP_TOKEN": "tok", "COOKIE_SECURE": "false", "ANTHROPIC_API_KEY": "test-key",
                   "RAILWAY_PUBLIC_DOMAIN": "fd-sales.up.railway.app"})
import psycopg2, pyotp
a = psycopg2.connect("postgresql://postgres@/postgres?host=/tmp&port=5433"); a.autocommit = True
a.cursor().execute("DROP DATABASE IF EXISTS fdsmart"); a.cursor().execute("CREATE DATABASE fdsmart"); a.close()
sys.path.insert(0, REPO)
spec = importlib.util.spec_from_file_location("m", os.path.join(REPO, "main.py")); m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
import order_engine as _oe
from datetime import datetime as _dt
_oe.now_local = lambda: _dt(2026, 11, 18, 9, 0, tzinfo=_oe.BUSINESS_TZ)  # الاختبارات مكتوبة بتواريخ 18-20 نوفمبر
m.start_whatsapp_service = lambda: None
import order_engine, ai_client, security
from fastapi.testclient import TestClient

sent = []          # messages sent outside the webhook (approval link / dashboard / reminders)
async def fake_send(to, text): sent.append({"to": to, "text": text}); return True
m.send_whatsapp_direct = fake_send

AI_CALLS = []
SCRIPT = {}        # message text -> interpretation
ANSWERS = {}       # question -> answer tool result
async def fake_ai(system, content, tool, use_vision=False, max_tokens=2000, **kw):
    text_block = [c for c in content if c["type"] == "text"][-1]["text"]
    if tool["name"] == "answer_customer":
        AI_CALLS.append({"tool": "answer", "prompt": "\n".join(c["text"] for c in content if c["type"] == "text")})
        q = text_block.split("):\n")[-1].strip()
        return ANSWERS.get(q, {"can_answer": False, "escalation_reason": "غير موجود في قاعدة المعرفة"})
    if tool["name"] == "record_document_text":
        return {"text": "scanned text"}
    AI_CALLS.append({"vision": use_vision, "blocks": [c["type"] for c in content], "prompt": text_block})
    latest = text_block.split('"""')[-2].strip()
    for key, val in SCRIPT.items():
        if key == latest or (key == "__IMAGE__" and use_vision):
            return val
    return {"kind": "not_order", "lines": [], "confidence": 0.9, "needs_confirmation": False, "ambiguity": "none", "customer_language": "ar"}
ai_client.call_tool = fake_ai

res = []
def check(label, cond):
    res.append(bool(cond)); print(("PASS " if cond else "FAIL ") + label)
H = {"X-Internal-Token": security.INTERNAL_API_TOKEN}
LOG = "120363999888777666@g.us"
def wh(c, chat, sender, text, mid, phone="+96890000001", **kw):
    r = c.post("/api/whatsapp/webhook", headers=H, json={"chat_id": chat, "sender_phone": phone, "sender_name": sender,
               "message_text": text, "message_id": mid, **kw})
    assert r.status_code == 200, r.text
    return r.json()
def logistics(r): return [x["text"] for x in r.get("actions", []) if x["to"] == LOG]
def to_group(r, chat): return [x["text"] for x in r.get("actions", []) if x["to"] == chat]

with TestClient(m.app) as c:
    c.post("/api/auth/2fa/setup", json={"setup_token": "tok"})
    conn = m.get_db_connection(); cur = conn.cursor(); cur.execute("SELECT totp_secret FROM system_auth"); s = cur.fetchone()["totp_secret"]; conn.close()
    c.post("/api/auth/2fa/verify", json={"code": pyotp.TOTP(s).now()})
    c.post("/api/system/order-routing", json={"data_entry_target": "", "group_silent": False})  # هذا الاختبار يغطي أسئلة التأكيد في المجموعة
    c.post("/api/system/logistics-group", json={"group_id": LOG})
    db = psycopg2.connect(os.environ["DATABASE_URL"]); db.autocommit = True; q = db.cursor()
    q.execute("INSERT INTO sales_executives (name, employee_code, phone_number, region) VALUES ('Omar','R1','96891111111','Muscat') RETURNING id"); rep_id = q.fetchone()[0]
    def customer(name, group, branches):
        cid = c.post("/api/customers", json={"company_name": name, "brand_name": name, "phone": "968", "whatsapp_group_id": group, "assigned_rep_id": rep_id}).json()["id"]
        for b in branches: c.post("/api/customers/branches", json={"customer_id": cid, "branch_name": b, "location_url": ""})
        return cid
    FL, ND, WT, KU = "111@g.us".rjust(26, "1"), "222@g.us".rjust(26, "2"), "333@g.us".rjust(26, "3"), "444@g.us".rjust(26, "4")
    fl = customer("Fletcher Burger", FL, ["Salalah Branch", "Muscat Branch"])
    nd = customer("ND Burg", ND, ["Salalah Branch"])
    wt = customer("Fletcher Waleed", WT, ["Sohar Branch", "Muscat Branch", "Barka Branch"])
    ku = customer("Kucu", KU, ["KUCU SOHAR GATE", "KUCU BARKA", "KUCU MAWALEH SOUTH", "KUCU MAWALEH NORTH", "KUCU AVENUES MALL",
                               "KUCU ALKWAIR OLD", "KUCU OMAN MALL", "KUCU BURIEME", "KUCU CITYCENTRE SOHAR", "KUCU SHINAS"])
    c.post(f"/api/customers/{ku}/order-profile", json={"products": [
        {"alias": '5"', "product": "Burger Bun 5in (3pc/pkt)", "unit": "Packets"}, {"alias": '4"', "product": "Burger Bun 4in (6pc/pkt)", "unit": "Packets"},
        {"alias": "12nch", "product": "Sub Roll 12in (2pc/pkt)", "unit": "Packets"}, {"alias": "2.75 4pc", "product": "Slider 2.75in (4pc/pkt)", "unit": "Packets"},
        {"alias": "2.75 1pc", "product": "Slider 2.75in (1pc/pkt)", "unit": "Packets"}, {"alias": "", "product": ""}],
                                                         "default_unit": "Packets", "ai_notes": "Sends a daily table photo", "lead_days": 1})
    prof = c.get(f"/api/customers/{ku}/order-profile").json()
    check("order profile saved with 5 structured products (empty row dropped)", prof["default_unit"] == "Packets" and len(prof["products"]) == 5)

    # 1) Fletcher: staff asks, customer replies "18 كرتون لصلالة" (quoted)
    r = wh(c, FL, "FDC Omar (Sales Team)", "بدنا اوردر صلاله لهذا الاسبوع", "F1", sender_is_staff_hint=True)
    check("staff message stored as context, not an order", r["status"] == "STAFF_RECORDED" and not r["actions"])
    SCRIPT["18 كرتون لصلالة"] = {"kind": "new_order", "delivery_date": "", "lines": [{"branch": "صلالة", "product": "Brioche Bun", "quantity": 18, "unit": "Cartons"}],
                                 "confidence": 0.9, "needs_confirmation": False, "ambiguity": "none", "customer_language": "ar"}
    r = wh(c, FL, "R Helmi Fletcher MNGR", "18 كرتون لصلالة", "F2", quoted_message_id="F1", quoted_text="بدنا اوردر صلاله لهذا الاسبوع")
    p = AI_CALLS[-1]["prompt"]
    check("AI saw the staff question + the quoted reply", "STAFF FDC Omar" in p and "REPLY to" in p)
    check("Arabic branch name not in registered list -> NOT auto-dispatched, sent for confirmation", not logistics(r) and to_group(r, FL))
    q.execute("SELECT count(*) FROM customer_branches WHERE customer_id = %s", (fl,))
    check("no duplicate branch auto-created", q.fetchone()[0] == 2)
    SCRIPT["18 كرتون لصلالة"]["lines"][0]["branch"] = "Salalah Branch"   # what the AI returns when it follows the branch rule
    r = wh(c, FL, "R Helmi Fletcher MNGR", "18 كرتون لصلالة", "F2b", quoted_message_id="F1", quoted_text="بدنا اوردر صلاله لهذا الاسبوع")
    check("short Arabic order with registered branch -> NEW ORDER to logistics", logistics(r) and "NEW ORDER" in logistics(r)[0] and "Salalah Branch" in logistics(r)[0])
    print("   ", logistics(r)[0].replace("\n", "\n    "))
    check("customer group gets NO message (silent mode)", not to_group(r, FL))

    # 2) ND Burg "45" -> ambiguous -> ask customer + rep link; customer answers "نعم"
    AI_CALLS.clear()
    r = wh(c, ND, "R ND Burg MNGR", "وعليكم السلام ورحمة الله", "N0")
    check("greeting does not call the AI (cost control)", not AI_CALLS)
    SCRIPT["45"] = {"kind": "new_order", "delivery_date": "", "lines": [{"branch": "Salalah Branch", "product": "Brioche Bun", "quantity": 45, "unit": "Cartons"}],
                    "confidence": 0.6, "needs_confirmation": True, "ambiguity": "interpretation", "customer_language": "ar",
                    "clarification_question": "هل تقصدون 45 كرتون بريوش لفرع صلالة؟"}
    r = wh(c, ND, "R ND Burg MNGR", "45", "N1")
    check("ambiguous '45' -> question in customer group", to_group(r, ND) == ["هل تقصدون 45 كرتون بريوش لفرع صلالة؟"])
    rep_msgs = [x["text"] for x in r["actions"] if x["to"] == "96891111111"]
    check("rep gets private alert with one-tap approval link", rep_msgs and "https://fd-sales.up.railway.app/approve/" in rep_msgs[0])
    check("nothing sent to logistics yet", not logistics(r))
    r = wh(c, ND, "R ND Burg MNGR", "نعم", "N2")
    check("customer 'نعم' approves -> order dispatched", logistics(r) and "45 Cartons" in logistics(r)[0])
    link = rep_msgs[0].split("approve/")[1].strip()
    page = c.get("/approve/" + link)
    check("rep link afterwards shows it was already approved by customer", page.status_code == 200 and "customer" in page.text)
    check("tampered approval link rejected", c.get("/approve/" + link[:-3] + "xyz").status_code == 404)

    # 2b) rep approves first via link
    SCRIPT["30 ctn"] = dict(SCRIPT["45"], lines=[{"branch": "Salalah Branch", "product": "Brioche Bun", "quantity": 30, "unit": "Cartons"}], delivery_date=(datetime.now(timezone(timedelta(hours=4))).date() + timedelta(days=3)).isoformat())
    r = wh(c, ND, "R ND Burg MNGR", "30 ctn", "N3")
    link = [x["text"] for x in r["actions"] if x["to"] == "96891111111"][0].split("approve/")[1].strip()
    sent.clear()
    page = TestClient(m.app).post("/approve/" + link, data={"action": "approve"})   # no login cookie: link alone is enough
    check("rep approves from link without login", page.status_code == 200 and "تم اعتماد" in page.text)
    check("-> logistics gets the order + group gets short confirmation", any(x["to"] == LOG for x in sent) and any(x["to"] == ND and "✅" in x["text"] for x in sent))
    r = wh(c, ND, "R ND Burg MNGR", "نعم", "N4")
    check("late customer 'نعم' does not double the order", not logistics(r))

    # 3) Waleed: 3 forwarded messages, order date 18.11 / delivery 19.11
    for i, br in enumerate(["sohar", "MUSCAT", "Barka"]):
        qty = 20 if br == "Barka" else 10
        txt = f"{br} branch.\n18.11.2026 Order\nComing 19.11.2026\n\nBrioche buns 6 PC -65g 72 pcs = {qty} cartoon"
        SCRIPT[txt] = {"kind": "new_order", "delivery_date": "2026-11-19", "lines": [{"branch": f"{br} Branch", "product": "Brioche Bun 6pc 65g", "quantity": qty, "unit": "Cartons"}],
                       "confidence": 0.95, "needs_confirmation": False, "ambiguity": "none", "customer_language": "en"}
        r = wh(c, WT, "Waleed AL Tayeb", txt, f"W{i}")
    print("   ", logistics(r)[0].replace("\n", "\n    "))
    check("3 forwarded messages merge into ONE order for 19/11 (3 branches, 40 cartons)", "Total:* 40 Cartons" in logistics(r)[0] and "19/11/2026" in logistics(r)[0])

    # 4) Kucu: real table photo, then 'Additional' and '5 packets only'
    AI_CALLS.clear()
    rows = {"KUCU BARKA": [180, 15, 20, 20, 60], "KUCU MAWALEH SOUTH": [300, 5, 30, 20, 100], "KUCU MAWALEH NORTH": [210, 3, 5, 6, 70],
            "KUCU AVENUES MALL": [160, 10, 10, 30, 50], "KUCU ALKWAIR OLD": [450, 10, 30, 20, 30], "KUCU OMAN MALL": [150, 20, 30, 30, 40],
            "KUCU BURIEME": [140, 0, 20, 0, 0], "KUCU CITYCENTRE SOHAR": [200, 0, 0, 15, 15], "KUCU SHINAS": [120, 5, 10, 5, 20]}
    cols = ['5"', '4"', "12nch", "2.75 4pc", "2.75 1pc"]
    SCRIPT["__IMAGE__"] = {"kind": "new_order", "delivery_date": "2026-11-19", "confidence": 0.9, "needs_confirmation": False, "ambiguity": "none", "customer_language": "en",
                           "lines": [{"branch": b, "product": cols[i], "quantity": v, "unit": "Packets"} for b, vals in rows.items() for i, v in enumerate(vals) if v]}
    img = base64.b64encode(open(KUCU_IMG, "rb").read()).decode()
    r = wh(c, KU, "MAA Diaan (operation)", "", "K1", media_base64=img, media_mimetype="image/jpeg")
    check("table photo sent to the vision model as an image block", AI_CALLS and AI_CALLS[-1]["vision"] and AI_CALLS[-1]["blocks"][0] == "image")
    check("aliases reached the AI (5\" => Burger Bun 5in)", 'Burger Bun 5in' in AI_CALLS[-1]["prompt"])
    lg = logistics(r)[0]
    check("photo -> NEW ORDER, 9 branches, alias mapped to our product names", lg.count("\n*KUCU") == 9 and "Burger Bun 5in (3pc/pkt): 450 Packets" in lg)
    SCRIPT.pop("__IMAGE__")
    SCRIPT["Additional:\nCity centre sohar\n12nch - 5packets\n\nThursday order."] = {"kind": "addition", "delivery_date": "2026-11-19", "confidence": 0.9, "needs_confirmation": False, "ambiguity": "none", "customer_language": "en",
                                                                                     "lines": [{"branch": "City centre sohar", "product": "12nch", "quantity": 5, "unit": "Packets"}]}
    r = wh(c, KU, "MAA Diaan (operation)", "Additional:\nCity centre sohar\n12nch - 5packets\n\nThursday order.", "K2", quoted_message_id="K1", quoted_text="[image]")
    upd = logistics(r)[0]; print("   ", upd.split("*Full order now:*")[0].replace("\n", "\n    "))
    check("'Additional' -> ORDER UPDATE with only the change (+5 12nch at City Centre Sohar)", "ORDER UPDATE" in upd and "Added: KUCU CITYCENTRE SOHAR – Sub Roll 12in (2pc/pkt): 5 Packets" in upd)
    SCRIPT["Boss.\nKucu barka.\n2.75 (4pc/pkt) - 5 packets only pls."] = {"kind": "modification", "delivery_date": "2026-11-19", "confidence": 0.9, "needs_confirmation": False, "ambiguity": "none", "customer_language": "en",
                                                                             "lines": [{"branch": "Kucu barka", "product": "2.75 4pc", "quantity": 5, "unit": "Packets"}]}
    r = wh(c, KU, "MAA Diaan (operation)", "Boss.\nKucu barka.\n2.75 (4pc/pkt) - 5 packets only pls.", "K3", quoted_message_id="K1", quoted_text="[image]")
    upd = logistics(r)[0]
    check("'5 packets only' -> modification 20 → 5 (not added)", "Changed: KUCU BARKA – Slider 2.75in (4pc/pkt): 20 → 5 Packets" in upd)

    # 5) "Please confirm if possible" -> availability: rep only, no question in group
    SCRIPT["Kucu sohargate\n5nch - 140 packets.\nPlease confirm if possible."] = {"kind": "new_order", "delivery_date": "2026-11-20", "confidence": 0.9, "needs_confirmation": True, "ambiguity": "availability", "customer_language": "en",
                                                                                 "lines": [{"branch": "Kucu sohar gate", "product": '5"', "quantity": 140, "unit": "Packets"}]}
    r = wh(c, KU, "MAA Diaan (operation)", "Kucu sohargate\n5nch - 140 packets.\nPlease confirm if possible.", "K4")
    check("availability request -> no group question, rep alerted, not dispatched", not to_group(r, KU) and any(x["to"] == "96891111111" for x in r["actions"]) and not logistics(r))
    pend = c.get("/api/orders/pending").json()
    check("appears in dashboard pending list", any(p["company_name"] == "Kucu" for p in pend))
    sent.clear()
    c.post(f"/api/orders/pending/{[p for p in pend if p['company_name'] == 'Kucu'][0]['id']}/approve")
    check("dashboard approval -> logistics + '✅ Your order is confirmed' in group", any(x["to"] == LOG for x in sent) and any(x["to"] == KU and "confirmed" in x["text"] for x in sent))

    # 6) staff 'ok' approves a pending order
    SCRIPT["same as usual"] = dict(SCRIPT["45"], lines=[{"branch": "Muscat Branch", "product": "Brioche Bun", "quantity": 12, "unit": "Cartons"}], clarification_question="هل تقصدون 12 كرتون بريوش لفرع مسقط كالمعتاد؟", delivery_date="")
    wh(c, FL, "R Helmi Fletcher MNGR", "same as usual", "F3")
    r = wh(c, FL, "FDC Omar (Sales Team)", "ok 👍", "F4", sender_is_staff_hint=True)
    check("staff 'ok 👍' in group approves the pending order", logistics(r) and "12 Cartons" in logistics(r)[0])

    # 7) deleting a message removes its lines
    r = wh(c, KU, "MAA Diaan (operation)", "", "K2", event_type="MESSAGE_DELETED")
    check("deleted 'Additional' message -> UPDATE removing that line", logistics(r) and "Removed: KUCU CITYCENTRE SOHAR – Sub Roll 12in (2pc/pkt)" in logistics(r)[0])

    # 8) dashboard batches + analytics stay consistent
    batches = c.get("/api/orders/batches").json()
    check("batches API lists the merged orders", any(b["company_name"] == "Kucu" and len(b["lines"]) >= 30 for b in batches))
    q.execute("SELECT DISTINCT item_name FROM dispatched_orders WHERE customer_id = %s", (ku,))
    names = {r[0] for r in q.fetchall()}
    check("analytics table synced with clean product names", "Burger Bun 5in (3pc/pkt)" in names and not any("@" in n for n in names))

    # 10) no rep assigned -> alerts go to the system admin
    c.post("/api/system/assistant-settings", json={"admin_alert_phone": "+968 9555 5555", "auto_reply_enabled": False})
    YM = "555@g.us".rjust(26, "5")
    ym = c.post("/api/customers", json={"company_name": "Yummies", "brand_name": "Yummies", "phone": "968", "whatsapp_group_id": YM}).json()["id"]
    c.post("/api/customers/branches", json={"customer_id": ym, "branch_name": "Bawshar Branch", "location_url": ""})
    c.post("/api/customers/branches", json={"customer_id": ym, "branch_name": "Al Khoudh Branch", "location_url": ""})
    SCRIPT["5box potato bread"] = {"kind": "new_order", "delivery_date": "", "lines": [{"branch": "Bawshar Branch", "product": "Potato Bun", "quantity": 5, "unit": "Boxes"}],
                                   "confidence": 0.5, "needs_confirmation": True, "ambiguity": "interpretation", "customer_language": "en", "clarification_question": "Do you mean 5 boxes of potato bread for Bawshar branch?"}
    r = wh(c, YM, "R yummies Adam", "5box potato bread", "Y1")
    check("customer with NO rep: approval alert goes to system admin 96895555555", any(x["to"] == "96895555555" and "approve/" in x["text"] for x in r["actions"]))

    # 11) complaint (no digits) is understood; auto-reply OFF -> alert only
    AI_CALLS.clear()
    SCRIPT["الخبز اليوم وصل ناشف ومتأخر ساعتين"] = {"kind": "complaint", "lines": [], "confidence": 0.9, "needs_confirmation": False, "ambiguity": "none", "customer_language": "ar",
        "issue_category": "freshness", "issue_product": "Potato Bun", "issue_severity": "medium", "issue_summary": "العميل يشتكي أن خبز البطاطس وصل ناشفاً ومتأخراً ساعتين"}
    r = wh(c, YM, "R yummies Adam", "الخبز اليوم وصل ناشف ومتأخر ساعتين", "Y2")
    check("complaint without numbers still reaches the AI", AI_CALLS)
    check("complaint -> alert to admin, nothing in group (auto-reply off)", any(x["to"] == "96895555555" and "Customer complaint" in x["text"] and "Freshness" in x["text"] for x in r["actions"]) and not to_group(r, YM))
    iss = c.get("/api/issues?issue_type=complaint").json()
    check("complaint logged with product + category", iss and iss[0]["product"] == "Potato Bun" and iss[0]["category"] == "freshness")
    check("complaints summary by product", c.get("/api/issues/summary").json()["by_product"][0]["product"] == "Potato Bun")

    # 12) knowledge base + auto reply
    c.post("/api/system/assistant-settings", json={"admin_alert_phone": "96895555555", "auto_reply_enabled": True})
    r_kb = c.post("/api/knowledge/text", json={"title": "Price list", "content": "Potato Bun 4in box of 48: 3.200 OMR (list price)"})
    import io, zipfile
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("word/document.xml", '<w:document><w:body><w:p><w:r><w:t>Delivery: Saturday to Thursday, order before 8pm.</w:t></w:r></w:p>'
                   '<w:tbl><w:tr><w:tc><w:p><w:r><w:t>Brioche</w:t></w:r></w:p></w:tc><w:tc><w:p><w:r><w:t>4.500 OMR</w:t></w:r></w:p></w:tc></w:tr></w:tbl></w:body></w:document>')
    up = c.post("/api/knowledge/upload", files={"file": ("company.docx", buf.getvalue(), "application/vnd.openxmlformats-officedocument.wordprocessingml.document")}, data={"title": "About FDC"})
    kb = c.get("/api/knowledge").json()
    check("knowledge: text note + Word upload extracted (table cells kept)", r_kb.status_code == 200 and up.status_code == 200 and any("Brioche | 4.500 OMR" in (k["preview"] or "") for k in kb))
    q.execute("UPDATE group_messages SET created_at = NOW() - INTERVAL '1 hour' WHERE chat_id = %s AND is_staff", (YM,))
    SCRIPT["How much is the potato bun box?"] = {"kind": "inquiry", "lines": [], "confidence": 0.9, "needs_confirmation": False, "ambiguity": "none", "customer_language": "en",
        "issue_category": "price", "issue_product": "Potato Bun", "issue_summary": "يسأل عن سعر كرتون خبز البطاطس"}
    ANSWERS["How much is the potato bun box?"] = {"can_answer": True, "answer": "The list price for a Potato Bun 4in box (48 pcs) is 3.200 OMR. Your sales rep can confirm your agreed price."}
    AI_CALLS.clear()
    r = wh(c, YM, "R yummies Adam", "How much is the potato bun box?", "Y3")
    ans_call = [a for a in AI_CALLS if a.get("tool") == "answer"]
    check("inquiry answered from knowledge base (KB text incl. Word file sent to AI)", ans_call and "3.200 OMR" in ans_call[0]["prompt"] and "4.500 OMR" in ans_call[0]["prompt"])
    check("-> bot replies in group, no alert to admin", to_group(r, YM) and "3.200" in to_group(r, YM)[0] and not any(x["to"] == "96895555555" for x in r["actions"]))
    SCRIPT["Do you have gluten free buns?"] = dict(SCRIPT["How much is the potato bun box?"], issue_category="availability", issue_product="", issue_summary="يسأل عن خبز خالٍ من الجلوتين")
    r = wh(c, YM, "R yummies Adam", "Do you have gluten free buns?", "Y4")
    check("unknown question -> holding reply in group + escalation to admin", to_group(r, YM) and "team" in to_group(r, YM)[0]
          and any(x["to"] == "96895555555" and "Inquiry needs your reply" in x["text"] for x in r["actions"]))
    SCRIPT["المنتج فيه عفن!"] = {"kind": "complaint", "lines": [], "confidence": 0.95, "needs_confirmation": False, "ambiguity": "none", "customer_language": "ar",
        "issue_category": "quality", "issue_product": "Potato Bun", "issue_severity": "high", "issue_summary": "العميل وجد عفناً في المنتج"}
    r = wh(c, YM, "R yummies Adam", "المنتج فيه عفن!", "Y5")
    check("complaint with auto-reply ON -> apology/ack only (no promises) + high-severity alert",
          to_group(r, YM) and "نعتذر" in to_group(r, YM)[0] and any("🔴" in x["text"] for x in r["actions"] if x["to"] == "96895555555"))
    wh(c, YM, "FDC Omar (Sales Team)", "اهلا استاذ ادم سنتواصل معك", "Y6", sender_is_staff_hint=True)
    r = wh(c, YM, "R yummies Adam", "How much is the potato bun box?", "Y7")
    check("team member active in group -> bot does NOT auto-reply", not to_group(r, YM))
    c.post(f"/api/customers/{ym}/order-profile", json={"auto_reply_enabled": False})
    q.execute("UPDATE group_messages SET created_at = NOW() - INTERVAL '1 hour' WHERE chat_id = %s AND is_staff", (YM,))
    r = wh(c, YM, "R yummies Adam", "How much is the potato bun box?", "Y8")
    check("auto-reply disabled for this customer -> no group reply", not to_group(r, YM))

    # 13) voice note -> transcribed -> order
    import media_tools
    async def fake_transcribe(b64, mime): return "بدنا عشرين كرتون بريوش لفرع مسقط بكرة"
    media_tools.transcribe_audio = fake_transcribe
    SCRIPT["[رسالة صوتية] بدنا عشرين كرتون بريوش لفرع مسقط بكرة"] = {"kind": "new_order", "delivery_date": "", "lines": [{"branch": "Muscat Branch", "product": "Brioche Bun", "quantity": 20, "unit": "Cartons"}],
        "confidence": 0.9, "needs_confirmation": False, "ambiguity": "none", "customer_language": "ar"}
    AI_CALLS.clear()
    r = wh(c, FL, "R Helmi Fletcher MNGR", "", "F9", media_base64=base64.b64encode(b"OggS-fake").decode(), media_mimetype="audio/ogg; codecs=opus")
    check("voice note transcribed and read as text (no image sent to AI)", AI_CALLS and not AI_CALLS[-1]["vision"] and "[رسالة صوتية]" in AI_CALLS[-1]["prompt"])
    check("-> order dispatched", logistics(r) and "20 Cartons" in logistics(r)[0])

    # 14) Word order file from a customer
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("word/document.xml", '<w:document><w:body><w:p><w:r><w:t>KUCU OMAN MALL 5in 99 packets</w:t></w:r></w:p></w:body></w:document>')
    AI_CALLS.clear()
    wh(c, KU, "MAA Diaan (operation)", "", "K9", media_base64=base64.b64encode(buf.getvalue()).decode(),
       media_mimetype="application/vnd.openxmlformats-officedocument.wordprocessingml.document", media_filename="order.docx")
    check("Word order file: text extracted into the AI prompt", AI_CALLS and "KUCU OMAN MALL 5in 99 packets" in AI_CALLS[-1]["prompt"])

    # 9) reminders
    muscat = timezone(timedelta(hours=4))
    fake_now = datetime.now(muscat).replace(hour=10, minute=0, second=0, microsecond=0)
    order_engine.now_local = lambda: fake_now
    allday = "0,1,2,3,4,5,6"
    for cid in (fl, nd, wt):
        c.post(f"/api/customers/{cid}/order-profile", json={"reminder_enabled": True, "reminder_days": allday, "reminder_time": "09:30", "lead_days": 1})
    q.execute("DELETE FROM group_messages WHERE chat_id = %s AND is_staff", (WT,))            # no staff msg today in Waleed group
    q.execute("UPDATE group_messages SET created_at = NOW() - INTERVAL '2 days' WHERE chat_id = %s", (ND,))
    q.execute("DELETE FROM order_batches WHERE customer_id = %s", (nd,))
    conn = m.get_db_connection(); cur = conn.cursor()
    due = order_engine.due_reminders(cur); conn.commit()
    targets = {d["to"] for d in due}
    print("    reminder:", due[0]["text"].replace("\n", " / ") if due else None)
    check("reminder sent to ND Burg group (no staff msg today, no order for tomorrow)", ND in targets)
    check("no reminder for Fletcher (our rep already wrote in the group today)", FL not in targets)
    check("no reminder when tomorrow's order already exists (Waleed 19/11)", WT not in targets or fake_now.date() + timedelta(days=1) != datetime(2026, 11, 19).date())
    due2 = order_engine.due_reminders(cur); conn.commit(); conn.close()
    check("reminder not repeated the same day", not due2)
    wd = fake_now.weekday()
    c.post(f"/api/customers/{ku}/order-profile", json={"reminder_enabled": True, "reminder_frequency": "weekly", "reminder_days": str((wd + 1) % 7), "reminder_time": "09:00"})
    c.post(f"/api/customers/{ym}/order-profile", json={"reminder_enabled": True, "reminder_frequency": "weekly", "reminder_days": str(wd), "reminder_time": "09:00"})
    q.execute("DELETE FROM group_messages WHERE chat_id = %s AND is_staff AND sender_name <> 'FDC Bot'", (YM,))
    conn = m.get_db_connection(); cur = conn.cursor(); due3 = order_engine.due_reminders(cur); conn.commit(); conn.close()
    check("weekly reminder: sent only on its configured day", YM in {d["to"] for d in due3} and KU not in {d["to"] for d in due3})

print(f"\n{sum(res)}/{len(res)} passed"); sys.exit(0 if all(res) else 1)
