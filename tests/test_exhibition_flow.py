"""Exhibition visitor bot, AI-retry queue, smarter branches + learning, approved-orders digest.
Usage: python3 -I test_exhibition_flow.py <repo>
"""
import asyncio, importlib.util, io, os, re, sys
REPO = sys.argv[1]
os.environ.update({"DATABASE_URL": "postgresql://postgres@/fdexpo?host=/tmp&port=5433", "APP_SECRET_KEY": "unit-test-secret-key-123456789",
                   "ADMIN_SETUP_TOKEN": "tok", "COOKIE_SECURE": "false", "ANTHROPIC_API_KEY": "test-key",
                   "RAILWAY_PUBLIC_DOMAIN": "fd-sales.up.railway.app"})
import psycopg2, pyotp
a = psycopg2.connect("postgresql://postgres@/postgres?host=/tmp&port=5433"); a.autocommit = True
a.cursor().execute("DROP DATABASE IF EXISTS fdexpo"); a.cursor().execute("CREATE DATABASE fdexpo"); a.close()
sys.path.insert(0, REPO)
spec = importlib.util.spec_from_file_location("m", os.path.join(REPO, "main.py")); m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
import order_engine as _oe0
from datetime import datetime as _dt0
_oe0.now_local = lambda: _dt0(2026, 11, 30, 9, 0, tzinfo=_oe0.BUSINESS_TZ)  # الاختبار مكتوب بتواريخ 1-3 ديسمبر
m.start_whatsapp_service = lambda: None
import ai_client, security, order_engine as oe, media_tools
from datetime import datetime
from fastapi.testclient import TestClient

sent = []
async def fake_send(to, text): sent.append({"to": to, "text": text}); return True
m.send_whatsapp_direct = fake_send
SCRIPT, CALLS, FAIL = {}, [], {"n": 0}
async def fake_ai(system, content, tool, use_vision=False, max_tokens=2000, temperature=0.0, **kw):
    prompt = "\n".join(c["text"] for c in content if c["type"] == "text")
    CALLS.append({"tool": tool["name"], "prompt": prompt, "temperature": temperature})
    if FAIL["n"] > 0:
        FAIL["n"] -= 1
        ai_client.LAST_ERROR["message"] = "Anthropic API 529: overloaded"
        return None
    if tool["name"] == "reply_to_visitor":
        latest = prompt.split("LATEST MESSAGE FROM VISITOR:\n")[-1].strip()
        return SCRIPT.get(latest, {"reply": "Happy to help!", "needs_human": False, "language": "en"})
    latest = prompt.split('"""')[-2].strip() if '"""' in prompt else ""
    return SCRIPT.get(latest, {"kind": "not_order", "lines": [], "confidence": 0.9, "needs_confirmation": False, "ambiguity": "none", "customer_language": "en"})
ai_client.call_tool = fake_ai

res = []
def check(label, cond):
    res.append(bool(cond)); print(("PASS " if cond else "FAIL ") + label)
H = {"X-Internal-Token": security.INTERNAL_API_TOKEN}
LOG, DE, ADMIN = "120363999888777666@g.us", "120363555444333222@g.us", "96899999999"
def wh(c, chat, sender, text, mid, **kw):
    r = c.post("/api/whatsapp/webhook", headers=H, json={"chat_id": chat, "sender_phone": kw.pop("phone", "+96890000001"), "sender_name": sender,
               "message_text": text, "message_id": mid, **kw})
    assert r.status_code == 200, r.text
    return r.json()
to = lambda r, chat: [x.get("text") for x in r.get("actions", []) if x["to"] == chat and x.get("text")]
files_to = lambda r, chat: [x for x in r.get("actions", []) if x["to"] == chat and x.get("file_path")]
def order(qty, branch, said="", date="2026-12-01", conf=0.95, kind="new_order", **extra):
    return {"kind": kind, "delivery_date": date, "lines": [{"branch": branch, "branch_as_written": said, "product": "Brioche Bun", "quantity": qty, "unit": "Cartons"}],
            "confidence": conf, "needs_confirmation": False, "ambiguity": "none", "customer_language": "en", **extra}

with TestClient(m.app) as c:
    c.post("/api/auth/2fa/setup", json={"setup_token": "tok"})
    conn = m.get_db_connection(); cur = conn.cursor(); cur.execute("SELECT totp_secret FROM system_auth"); s = cur.fetchone()["totp_secret"]; conn.close()
    c.post("/api/auth/2fa/verify", json={"code": pyotp.TOTP(s).now()})
    c.post("/api/system/logistics-group", json={"group_id": LOG})
    c.post("/api/system/assistant-settings", json={"admin_alert_phone": ADMIN, "auto_reply_enabled": False, "auto_reports_enabled": False})
    c.post("/api/system/order-routing", json={"data_entry_target": DE, "group_silent": False})
    G = "4" * 22 + "@g.us"
    cid = c.post("/api/customers", json={"company_name": "Kucu", "phone": "968", "whatsapp_group_id": G, "language": "en"}).json()["id"]
    for b, city in (("KUCU MUSCAT", "Muscat"), ("KUCU SOHAR GATE", "Sohar")):
        c.post("/api/customers/branches", json={"customer_id": cid, "branch_name": b, "location_url": "https://maps.google.com/?q=23.5880,58.3829", "city": city})

    # ---------------- A) Claude down -> retry queue, never straight to logistics ----------------
    print("\n-- AI outage --")
    SCRIPT["20 ctn khuwair"] = order(20, "KUCU MUSCAT", "khuwair")
    FAIL["n"] = 1
    r = wh(c, G, "Kucu", "20 ctn khuwair", "K1")
    check("AI down -> message queued, nothing to logistics / data entry", r["status"] == "SMART_QUEUED_FOR_RETRY" and not to(r, LOG) and not to(r, DE))
    check("admin alerted with the error", to(r, ADMIN) and "529" in to(r, ADMIN)[0])
    FAIL["n"] = 1
    r = wh(c, G, "Kucu", "10 ctn sohar", "K1b")
    check("second failure within 30 min -> no repeated admin alert", not to(r, ADMIN))
    conn = m.get_db_connection(); cur = conn.cursor()
    cur.execute("UPDATE ai_retry_queue SET next_try_at = NOW() - INTERVAL '1 minute'"); conn.commit(); conn.close()
    sent.clear()
    asyncio.run(m.retry_failed_ai_messages())
    check("retry after recovery -> order reaches DATA ENTRY", any(x["to"] == DE and "KUCU MUSCAT" in x["text"] for x in sent))
    check("... and still nothing to logistics", not any(x["to"] == LOG for x in sent))
    conn = m.get_db_connection(); cur = conn.cursor(); cur.execute("SELECT status FROM ai_retry_queue ORDER BY id"); st = [x["status"] for x in cur.fetchall()]; conn.close()
    check("queue rows marked done", st and all(x == "done" for x in st))
    t = c.get("/api/system/ai-test").json()
    check("AI self-test endpoint reports providers + queue", "providers" in t and "queued" in t)

    # ---------------- B) branches: neighbourhood understood + learned ----------------
    print("\n-- branches --")
    p = [x["prompt"] for x in CALLS if "REGISTERED BRANCHES" in x["prompt"]][-1]
    check("prompt gives each branch's city + location", "KUCU SOHAR GATE | city/area: Sohar" in p and "location: 23.5880,58.3829" in p)
    check("prompt tells the AI to map neighbourhoods and ask in one language", "NEIGHBOURHOOD" in p or "NEIGHBOURHOOD" in oe.SYSTEM_PROMPT)
    conn = m.get_db_connection(); cur = conn.cursor(); cur.execute("SELECT aliases FROM customer_branches WHERE branch_name='KUCU MUSCAT'"); al = cur.fetchone()["aliases"]; conn.close()
    check("confident mapping 'khuwair' -> KUCU MUSCAT learned as alternate name", "khuwair" in (al or ""))
    SCRIPT["15 ctn to khuwair pls"] = order(15, "khuwair", "khuwair", date="2026-12-02", conf=0.9)
    r = wh(c, G, "Kucu", "15 ctn to khuwair pls", "K2")
    check("next time the learned name is matched directly (no confirmation question)", not to(r, G) and to(r, DE) and "KUCU MUSCAT" in to(r, DE)[0])
    SCRIPT["5 ctn falaj"] = order(5, "KUCU SOHAR GATE", "falaj al qabail", date="2026-12-03", conf=0.6, needs_confirmation=True,
                                  ambiguity="interpretation", clarification_question="")
    r = wh(c, G, "Kucu", "5 ctn falaj", "K3")
    q = to(r, G)
    check("clarification question in ONE language (English customer, no Arabic text)", q and not re.search(r"[؀-ۿ]", q[0]))
    r = wh(c, G, "Kucu", "yes", "K4")
    conn = m.get_db_connection(); cur = conn.cursor(); cur.execute("SELECT aliases FROM customer_branches WHERE branch_name='KUCU SOHAR GATE'"); al = cur.fetchone()["aliases"]; conn.close()
    check("customer confirmed -> 'falaj al qabail' learned for KUCU SOHAR GATE", "falaj al qabail" in (al or ""))

    # ---------------- C) approved-orders digest ----------------
    print("\n-- digest --")
    subs = c.get("/api/orders/submissions").json()
    for i, sb in enumerate(sorted(subs, key=lambda x: x["id"])):
        r = wh(c, DE, "Data Entry", f"BKLSO-20260{i}00 approved", f"D{i}", quoted_message_id="q", quoted_text=f"Ref: FD-{sb['id']}")
        check(f"FD-{sb['id']} approved -> NOT sent to logistics immediately; data entry told it's queued",
              not to(r, LOG) and "next approved-orders summary" in to(r, DE)[0] and "16:00" in to(r, DE)[0])
    d = c.get("/api/orders/logistics-digest").json()
    check("digest preview lists the 3 approved orders", d["pending"] == 3 and d["mode"] == "digest")
    print("   ", d["preview"].replace("\n", "\n    "))
    sent.clear()
    c.post("/api/orders/logistics-digest/send")
    msg = [x["text"] for x in sent if x["to"] == LOG]
    check("send now -> ONE summary message to logistics", len(msg) == 1)
    check("summary has customer, order numbers, status and the delivery-plan note",
          "Kucu" in msg[0] and "BKLSO-2026000" in msg[0] and "Approved" in msg[0] and "delivery plan" in msg[0])
    sent.clear()
    r = c.post("/api/orders/logistics-digest/send").json()
    check("nothing new -> nothing sent again", r["status"] == "NOTHING_TO_SEND" and not sent)
    SCRIPT["add 5 more khuwair"] = order(5, "KUCU MUSCAT", "khuwair", kind="addition")
    r = wh(c, G, "Kucu", "add 5 more khuwair", "K5")
    sb = [x for x in c.get("/api/orders/submissions").json() if x["kind"] == "update"][0]
    wh(c, DE, "Data Entry", "approved", "D9", quoted_message_id="q", quoted_text=f"Ref: FD-{sb['id']}")
    c.post("/api/orders/logistics-digest/settings", json={"mode": "digest", "times": "09:00, 16:00"})
    oe_now = oe.now_local
    oe.now_local = lambda: datetime(2026, 12, 1, 16, 0, tzinfo=oe.BUSINESS_TZ)
    sent.clear()
    conn = m.get_db_connection(); cur = conn.cursor()
    due = oe.digest_due(cur); again = oe.digest_due(cur); conn.commit()
    text, _ = m.order_approval.build_digest(cur, "en"); conn.close()
    oe.now_local = oe_now
    check("scheduler slot 16:00 is due once per day", due and not again)
    check("updated order appears as 'Approved (updated)'", "Approved (updated)" in text)
    bad = c.post("/api/orders/logistics-digest/settings", json={"mode": "digest", "times": "abc"})
    check("invalid digest time refused", bad.status_code == 400)

    # ---------------- D) exhibition visitors ----------------
    print("\n-- exhibition --")
    c.post("/api/knowledge/text", json={"title": "Products", "content": "Brioche Bun 6pcs 65g: 1.900 OMR per pack. Shelf life frozen 6 months. We deliver across Oman."})
    pdf = b"%PDF-1.4\n%expo\n%%EOF"
    check("upload attachment (PDF)", c.post("/api/exhibition/upload-catalog", files={"file": ("FDC Expo 2026.pdf", pdf, "application/pdf")}).status_code == 200)
    c.post("/api/exhibition/config", json={"is_enabled": True, "greeting_text": "Welcome to FDC at the exhibition! Our catalogue is attached.", "smart_replies": True})
    cfg = c.get("/api/exhibition/config").json()
    check("config: enabled, smart replies on, file name kept", cfg["is_enabled"] and cfg["smart_replies"] and cfg["file_name"] == "FDC Expo 2026.pdf")
    V = "96877001122@s.whatsapp.net"
    r = wh(c, V, "Ahmed", "Hi", "V1", phone="+96877001122")
    check("first message 'Hi' -> greeting text + attached file + intro question (English), no AI call",
          to(r, V) == ["Welcome to FDC at the exhibition! Our catalogue is attached.", "Could you kindly share your name and your company's name? 🌷"]
          and files_to(r, V)
          and [x.get("text") or "FILE" for x in r["actions"] if x["to"] == V] == ["Welcome to FDC at the exhibition! Our catalogue is attached.", "FILE", "Could you kindly share your name and your company's name? 🌷"]
          and files_to(r, V)[0]["file_name"] == "FDC Expo 2026.pdf" and files_to(r, V)[0]["mimetype"] == "application/pdf")
    n_calls = len(CALLS)
    SCRIPT["How much is the brioche bun pack?"] = {"reply": "The Brioche Bun 6pcs is 1.900 OMR per pack 😊 Final pricing depends on quantity. What kind of business are you with?",
                                                   "needs_human": False, "language": "en", "lead": {"business_type": "cafe"},
                                                   "summary": "زائر يسأل عن سعر عبوة البريوش، نشاطه مقهى."}
    r = wh(c, V, "Ahmed", "How much is the brioche bun pack?", "V2", phone="+96877001122")
    check("question -> natural answer from knowledge, no repeated greeting/file", to(r, V) and "1.900" in to(r, V)[0] and not files_to(r, V))
    vc = [x for x in CALLS[n_calls:] if x["tool"] == "reply_to_visitor"]
    check("AI got the knowledge base (cached block) + the conversation so far",
          vc and "Brioche Bun 6pcs 65g" in vc[0]["prompt"] and "Welcome to FDC" in vc[0]["prompt"])
    SCRIPT["Can you send samples to our hotel in Nizwa? I'm Ahmed from Falaj Hotel"] = {
        "reply": "Of course — our sales team will arrange samples for Falaj Hotel and contact you shortly.",
        "needs_human": True, "human_reason": "Samples requested for a hotel in Nizwa", "language": "en",
        "lead": {"name": "Ahmed", "business": "Falaj Hotel", "business_type": "hotel", "city": "Nizwa", "interest": "samples"},
        "summary": "أحمد من فندق فلج في نزوى، سأل عن سعر البريوش ويطلب عينات للفندق."}
    r = wh(c, V, "Ahmed", "Can you send samples to our hotel in Nizwa? I'm Ahmed from Falaj Hotel", "V3", phone="+96877001122")
    check("samples request -> polite reply to visitor", to(r, V) and "samples" in to(r, V)[0])
    check("... and admin alerted with name, business, summary and wa.me link", to(r, ADMIN) and "Falaj Hotel" in to(r, ADMIN)[0]
          and "wa.me/96877001122" in to(r, ADMIN)[0] and "يطلب عينات" in to(r, ADMIN)[0])
    vc = [x for x in CALLS if x["tool"] == "reply_to_visitor"][-1]
    check("previous summary passed to the AI so it can update it", "PREVIOUS SUMMARY: زائر يسأل عن سعر عبوة البريوش" in vc["prompt"])
    r = wh(c, V, "FDC Sales", "Hi Ahmed, this is Salim from FDC — I'll call you now.", "S1", phone="+96899999999", is_from_me=True)
    r = wh(c, V, "Ahmed", "great thanks, what time?", "V4", phone="+96877001122")
    check("after a team member replies manually, the bot stays silent", not to(r, V))
    leads = c.get("/api/exhibition/contacts").json()
    L = [x for x in leads if x["phone"] == "96877001122"]
    check("lead captured: name, business, city, follow-up flag, summary, WhatsApp name kept",
          L and L[0]["business"] == "Falaj Hotel" and L[0]["city"] == "Nizwa" and L[0]["needs_follow_up"]
          and "فندق فلج" in L[0]["summary"] and L[0]["whatsapp_name"] == "Ahmed")
    x = c.get("/api/exhibition/contacts.xlsx")
    import openpyxl
    wb = openpyxl.load_workbook(io.BytesIO(x.content))
    check("leads Excel export incl. summary", x.status_code == 200 and wb.active["D2"].value == "Falaj Hotel" and "فندق فلج" in (wb.active["H2"].value or ""))

    V2 = "96877003344@s.whatsapp.net"
    SCRIPT["السلام عليكم، عندكم خبز برجر؟"] = {"reply": "وعليكم السلام، أهلاً بك! نعم لدينا خبز البريوش للبرجر 6 حبات. هل لديك مطعم؟", "needs_human": False, "language": "ar"}
    r = wh(c, V2, "سالم", "السلام عليكم، عندكم خبز برجر؟", "W1", phone="+96877003344")
    check("first message that is also a question -> greeting + file + Arabic answer", len(to(r, V2)) == 2 and "البريوش" in to(r, V2)[1] and files_to(r, V2))
    FAIL["n"] = 1
    r = wh(c, V2, "سالم", "كم مدة التوصيل لصحار؟", "W2", phone="+96877003344")
    check("AI unavailable -> polite holding reply in visitor's language + admin alert", to(r, V2) and "فريقنا" in to(r, V2)[0] and to(r, ADMIN))
    async def fake_tr(b64, mime): return "do you have potato buns?"
    media_tools.transcribe_audio = fake_tr
    SCRIPT["do you have potato buns?"] = {"reply": "Yes we do! Potato buns come in packs of 4.", "needs_human": False, "language": "en"}
    r = wh(c, V, "Ahmed", "", "V5", phone="+96877001122", media_base64="AAAA", media_mimetype="audio/ogg")
    check("voice note from visitor transcribed (bot paused by staff -> silent but stored)", r["status"] in ("VISITOR_STAFF_HANDLING",))
    V3 = "96877005566@s.whatsapp.net"
    r = wh(c, V3, "Omar", "", "X1", phone="+96877005566", media_base64="AAAA", media_mimetype="audio/ogg")
    check("voice note from new visitor -> greeting + answer", len(to(r, V3)) == 2 and "Potato" in to(r, V3)[1])
    # أسلوب الرد: الرد الطويل أو الذي يذكر حدود البوت يُعاد صياغته مرة واحدة
    V9 = "96877200009@s.whatsapp.net"
    wh(c, V9, "Ali", "Hi", "R0", phone="+96877200009")
    LONG = ("يا علي، هذا رقم التواصل مع فريق المبيعات في شركة تنمية الغذاء. لم يتم تزويدي برقم هاتف محدد للفريق في المعلومات المتاحة لدي، "
            "لذلك سأتحقق من الرقم المناسب وسيتواصل معك أحد زملائنا قريباً. هل يمكنك تزويدي باسمك الكامل واسم شركتك ومدينتك ونوع نشاطك؟")
    SCRIPT["What is your contact number?"] = {"reply": LONG, "needs_human": False, "language": "ar"}
    n0 = len(CALLS)
    orig = fake_ai
    async def rewrite_ai(system, content, tool, **kw):
        if tool["name"] == "reply_to_visitor" and "Your draft reply was" in content[-1]["text"]:
            CALLS.append({"tool": "rewrite", "prompt": content[-1]["text"]})
            return {"reply": "هذا رقم الشركة الرسمي، وبيتواصل معك فريق المبيعات هنا. وش نوع نشاطك؟", "needs_human": False, "language": "ar"}
        return await orig(system, content, tool, **kw)
    ai_client.call_tool = rewrite_ai
    r = wh(c, V9, "Ali", "What is your contact number?", "R1", phone="+96877200009")
    ai_client.call_tool = orig
    check("long / 'لم يتم تزويدي' reply is rewritten once and the short version is sent",
          to(r, V9) == ["هذا رقم الشركة الرسمي، وبيتواصل معك فريق المبيعات هنا. وش نوع نشاطك؟"] and any(x["tool"] == "rewrite" for x in CALLS[n0:]))
    import visitor_chat
    check("reply guard: vocative / visitor's name rejected", not visitor_chat.reply_ok("يا عبدالله، عندنا تشكيلة واسعة", "عبدالله")
          and not visitor_chat.reply_ok("Hi Abdullah, yes we deliver", "Abdullah [ Sales ]"))
    check("reply guard: intro line + bullet list accepted", visitor_chat.reply_ok("الأحجام المتوفرة:\n• Mini – 35 جم\n• Midi – 65 جم\n• Maxi – 90 جم", "Ali"))
    check("prompt: answer only what was asked, bullets, no names, don't repeat questions",
          "ANSWER ONLY WHAT WAS ASKED" in visitor_chat.VISITOR_SYSTEM and "• Mini" in visitor_chat.VISITOR_SYSTEM
          and "never address the visitor by name" in visitor_chat.VISITOR_SYSTEM.lower().replace("NEVER", "never")
          and "Never repeat a question" in visitor_chat.VISITOR_SYSTEM)
    import visitor_chat
    check("style rules in the prompt (short, no self-talk, lead questions)",
          "لم يتم تزويدي" in visitor_chat.VISITOR_SYSTEM and "type of business" in visitor_chat.VISITOR_SYSTEM)

    # واتساب يخفي الرقم (LID): لا يُسجَّل المعرّف كرقم، ويُحدَّث عند وصول الرقم الحقيقي
    LIDCHAT = "174779499864278@lid"
    r = wh(c, LIDCHAT, "Hidden", "Hi", "L1", phone="+174779499864278", sender_is_lid=True)
    Lc = [x for x in c.get("/api/exhibition/contacts").json() if x["chat_id"] == LIDCHAT]
    check("LID sender: internal ID not stored as phone", Lc and Lc[0]["phone"] == "")
    check("... but the bot still replies in that chat", to(r, LIDCHAT))
    SCRIPT["Need samples please"] = {"reply": "Sure — our sales team will contact you here shortly.", "needs_human": True,
                                     "human_reason": "samples", "language": "en"}
    r = wh(c, LIDCHAT, "Hidden", "Need samples please", "L2", phone="+174779499864278", sender_is_lid=True)
    check("admin alert says the number is hidden (no fake wa.me link)", to(r, ADMIN) and "hidden by WhatsApp" in to(r, ADMIN)[0] and "wa.me/1747" not in to(r, ADMIN)[0])
    r = wh(c, LIDCHAT, "Hidden", "thanks", "L3", phone="+96899112233")
    Lc = [x for x in c.get("/api/exhibition/contacts").json() if x["chat_id"] == LIDCHAT]
    check("real number (senderPn) arrives later -> phone updated", Lc and Lc[0]["phone"] == "96899112233")
    # ربط المعرّف بالرقم من مزامنة جهات الاتصال: يكمل رقم زائر سابق، ويُستخدم للزوار الجدد
    LID2 = "255500011122233@lid"
    wh(c, LID2, "Old visitor", "Hi", "M1", phone="+255500011122233", sender_is_lid=True)
    bad = c.post("/api/internal/lid-map", json={"lid": "255500011122233", "phone": "96891112222"})
    check("lid-map endpoint requires the internal token", bad.status_code in (401, 403))
    r = c.post("/api/internal/lid-map", headers=H, json={"lid": "255500011122233", "phone": "96891112222"}).json()
    Lc = [x for x in c.get("/api/exhibition/contacts").json() if x["chat_id"] == LID2]
    check("contact-sync mapping fills the earlier visitor's phone", r["filled"] == 1 and Lc and Lc[0]["phone"] == "96891112222")
    c.post("/api/internal/lid-map", headers=H, json={"lid": "366600011122233", "phone": "96893334444"})
    wh(c, "366600011122233@lid", "New", "Hi", "M2", phone="+366600011122233", sender_is_lid=True)
    Lc = [x for x in c.get("/api/exhibition/contacts").json() if x["chat_id"] == "366600011122233@lid"]
    check("new LID visitor resolved from the saved mapping", Lc and Lc[0]["phone"] == "96893334444")
    x = c.get("/api/exhibition/contacts.xlsx")
    wb = openpyxl.load_workbook(io.BytesIO(x.content))
    phones = [str(c_.value) for c_ in wb.active["B"]]
    check("Excel export contains the resolved phone numbers", "96893334444" in phones and "96891112222" in phones)
    # المحادثة كاملة في اللوحة + رابط بديل للكتالوج
    msgs = c.get("/api/exhibition/contacts/" + V + "/messages").json()
    whos = [m["who"] for m in msgs]
    check("conversation viewer: visitor, bot and staff messages in order", whos[:3] == ["visitor", "bot", "bot"] and "staff" in whos and "visitor" in whos)
    check("conversation shows the greeting, the file and the bot's answers",
          any("Welcome to FDC" in m["text"] for m in msgs) and any(m["text"].startswith("📎") for m in msgs) and any("1.900" in m["text"] for m in msgs))
    r = wh(c, "96877300001@s.whatsapp.net", "F", "Hi", "C1", phone="+96877300001")
    fa = files_to(r, "96877300001@s.whatsapp.net")
    check("file action carries a download-link fallback", fa and "/catalog" in fa[0]["fallback_text"])
    pub = TestClient(m.app).get("/catalog")
    check("catalogue link is public and serves the file", pub.status_code == 200 and pub.content.startswith(b"%PDF"))
    check("prompt asks for Modern Standard Arabic, not dialect", "Modern Standard Arabic" in visitor_chat.VISITOR_SYSTEM and "وش" in visitor_chat.VISITOR_SYSTEM)

    # الترحيب بلغة الزائر
    c.post("/api/exhibition/config", json={"is_enabled": True, "greeting_text": "أهلاً بكم في شركة تنمية الغذاء", "greeting_text_en": "Welcome to Food Development Company", "smart_replies": True})
    check("English greeting text saved", c.get("/api/exhibition/config").json()["greeting_text_en"] == "Welcome to Food Development Company")
    r = wh(c, "96877100001@s.whatsapp.net", "John", "Hello", "G1", phone="+96877100001")
    check("visitor writes English -> English greeting + English intro question",
          to(r, "96877100001@s.whatsapp.net") == ["Welcome to Food Development Company", "Could you kindly share your name and your company's name? 🌷"])
    r = wh(c, "96877100002@s.whatsapp.net", "خالد", "مرحبا", "G2", phone="+96877100002")
    check("visitor writes Arabic -> Arabic greeting + Arabic intro question",
          to(r, "96877100002@s.whatsapp.net") == ["أهلاً بكم في شركة تنمية الغذاء", "لطفاً، ممكن تعرّفنا باسمك واسم شركتك؟ 🌷"])
    r = wh(c, "96877100003@s.whatsapp.net", "X", "👍", "G3", phone="+96877100003")
    check("language unknown (emoji) -> Arabic greeting", to(r, "96877100003@s.whatsapp.net")[:1] == ["أهلاً بكم في شركة تنمية الغذاء"])
    c.post("/api/exhibition/config", json={"is_enabled": True, "greeting_text": "أهلاً بكم في شركة تنمية الغذاء", "greeting_text_en": "", "smart_replies": True})
    r = wh(c, "96877100004@s.whatsapp.net", "Sam", "Hi", "G4", phone="+96877100004")
    check("English visitor but no English text -> Arabic greeting is used", to(r, "96877100004@s.whatsapp.net")[0] == "أهلاً بكم في شركة تنمية الغذاء")
    c.post("/api/exhibition/config", json={"is_enabled": True, "greeting_text": "أهلاً بكم", "greeting_text_en": "", "smart_replies": True, "ask_intro": False})
    check("intro question can be switched off", c.get("/api/exhibition/config").json()["ask_intro"] is False)
    r = wh(c, "96877100005@s.whatsapp.net", "Z", "مرحبا", "G5", phone="+96877100005")
    check("... then only the greeting is sent", to(r, "96877100005@s.whatsapp.net") == ["أهلاً بكم"])
    r = wh(c, "96899999999@s.whatsapp.net", "Admin", "test", "A1", phone="+96899999999")
    check("admin's own number is not treated as a visitor", not r.get("actions"))
    c.post("/api/exhibition/config", json={"is_enabled": False, "greeting_text": "x", "smart_replies": True})
    r = wh(c, "96877009999@s.whatsapp.net", "New", "Hi", "N1", phone="+96877009999")
    check("exhibition mode off -> no auto reply", not r.get("actions") and not r.get("reply_text"))

print(f"\n{sum(res)}/{len(res)} passed")
sys.exit(0 if all(res) else 1)
