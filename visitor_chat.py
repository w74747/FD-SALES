"""
visitor_chat.py — الرد الآلي في المحادثات الخاصة (وضع المعرض)

- أول رسالة من أي رقم جديد: نص الترحيب الذي يحدده مسؤول النظام + الملف المرفق (كتالوج).
- الرسائل التالية: رد طبيعي (غير جامد) من قاعدة المعرفة فقط، بلغة الزائر، مع سؤال تأهيلي خفيف أحياناً.
- ما لا تغطيه قاعدة المعرفة (أو طلب عرض سعر/عينات/زيارة): رد مؤقت لطيف + تنبيه فوري لمسؤول النظام برقم الزائر.
- إذا ردّ أحد من الفريق يدوياً في المحادثة يتوقف البوت فيها 30 دقيقة.
- كل زائر يُسجَّل كـ «عميل محتمل» (الاسم، النشاط، المدينة، الاهتمام) مع تصدير Excel بعد المعرض.
"""
import io
import logging
import re
import uuid
from typing import Optional

import ai_client
import i18n
import knowledge
import media_tools
import order_engine as oe

logger = logging.getLogger("SalesCRM.visitors")

GREET_AGAIN_DAYS = 7
STAFF_PAUSE_MINUTES = 30
CONTEXT_MESSAGES = 14
TRIVIAL_GREETING_RE = re.compile(
    r"^\s*(hi+|hello|hey|good\s*(morning|evening|afternoon)|salam|السلام عليكم(\s*ورحمة الله(\s*وبركاته)?)?|سلام|مرحب[اًا]?|هلا+|اهلا|أهلا|صباح الخير|مساء الخير|"
    r"thanks?|thank you|thx|ok(ay)?|شكرا|شكراً|مشكور|تمام|👍|🙏|🌹)[\s!.,؟?]*$", re.IGNORECASE)

SCHEMA = [
    """CREATE TABLE IF NOT EXISTS exhibition_contacts (
        chat_id VARCHAR(80) PRIMARY KEY,
        phone VARCHAR(30) DEFAULT '',
        name VARCHAR(150) DEFAULT '',
        language VARCHAR(2) DEFAULT '',
        business VARCHAR(200) DEFAULT '',
        business_type VARCHAR(100) DEFAULT '',
        city VARCHAR(100) DEFAULT '',
        interest TEXT DEFAULT '',
        message_count INTEGER DEFAULT 0,
        escalations INTEGER DEFAULT 0,
        needs_follow_up BOOLEAN DEFAULT FALSE,
        last_question TEXT DEFAULT '',
        first_seen TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
        last_seen TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
        greeted_at TIMESTAMP WITH TIME ZONE
    );""",
    "ALTER TABLE exhibition_contacts ADD COLUMN IF NOT EXISTS summary TEXT DEFAULT '';",
    "ALTER TABLE exhibition_contacts ADD COLUMN IF NOT EXISTS whatsapp_name VARCHAR(150) DEFAULT '';",
    """CREATE TABLE IF NOT EXISTS wa_lid_map (
        lid VARCHAR(40) PRIMARY KEY,
        phone VARCHAR(20) NOT NULL,
        updated_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
    );""",
    # تنظيف: معرّفات واتساب الداخلية التي سُجّلت سابقاً كأرقام هواتف
    "UPDATE exhibition_contacts SET phone = '' WHERE chat_id LIKE '%%@lid' AND phone = split_part(chat_id, '@', 1);",
]

VISITOR_TOOL = {
    "name": "reply_to_visitor",
    "description": "Write the next WhatsApp reply to a visitor/prospect of Food Development Co. and record what you learned.",
    "input_schema": {
        "type": "object",
        "properties": {
            "reply": {"type": "string", "description": "The WhatsApp message to send now, in the visitor's language. Natural, warm, short (1-5 lines)."},
            "needs_human": {"type": "boolean", "description": "True if a person from the sales team must follow up: the answer is not in the knowledge, "
                                                              "or the visitor asks for a quotation/samples/meeting/to become a customer/to place an order, or complains."},
            "human_reason": {"type": "string", "description": "If needs_human: what the team must do, in English, one line."},
            "send_file": {"type": "boolean", "description": "True only if the visitor asks (again) for the catalogue/brochure/price file."},
            "language": {"type": "string", "enum": ["en", "ar"]},
            "summary": {"type": "string", "description": "UPDATED running summary for the sales team, in Arabic, 1-3 short sentences: who the visitor is "
                                                          "(name, company, type, city), what they asked for/are interested in, and any follow-up needed. "
                                                          "Merge the PREVIOUS SUMMARY with what was learned now; keep facts, drop small talk."},
            "lead": {"type": "object", "properties": {
                "name": {"type": "string", "description": "The visitor's real name if they stated it (not the WhatsApp name)"},
                "business": {"type": "string", "description": "Company/shop/restaurant name if mentioned"},
                "business_type": {"type": "string", "description": "e.g. restaurant, cafe, hotel, supermarket, distributor, catering"},
                "city": {"type": "string"}, "interest": {"type": "string", "description": "Products or needs they mentioned, short"}}},
        },
        "required": ["reply", "needs_human", "language"],
    },
}

VISITOR_SYSTEM = """You are a member of the sales team of Food Development Company (FDC, شركة تنمية الغذاء), an industrial bakery in Oman supplying restaurants, cafes, hotels, retailers and caterers. FDC is at an exhibition and visitors message this WhatsApp number (FDC's official number).

ANSWER ONLY WHAT WAS ASKED
- Reply to the exact question and nothing more. Do not add extra facts, flavours, offers or details the visitor did not ask for.

STYLE — strict
- Short and natural, like a real person from the sales team, in the visitor's language. Usually 1–2 sentences.
- ARABIC = simple, friendly Modern Standard Arabic (فصحى مبسطة). Do NOT imitate Gulf/Omani dialect (no "وش"، "بيتواصل"، "أقدر"، "عطني"، "شلون"), even if the visitor writes in dialect. English = simple, clear English.
- NEVER address the visitor by name and never use a vocative ("يا عبدالله", "يا أخي", "Dear Ahmed"…). No greetings after the first message.
- NEVER talk about yourself, your information, your limits or the system (forbidden: "لم يتم تزويدي"، "المعلومات المتاحة لدي"، "سأتحقق"، "I don't have that information", "as an AI").
- At most one emoji, usually none. No headings, no bold.

LISTS (types, sizes, products, options)
- When the answer contains 2 or more items, write ONE short intro line, then each item on its OWN line starting with "• ", e.g.
  الأحجام المتوفرة:
  • Mini – 35 جم
  • Midi – 65 جم
  • Maxi – 90 جم
- Keep product names exactly as written in the knowledge (often English). One item per line so Arabic and English never mix on the same line. Maximum 8 items; if more, give the main ones and offer the catalogue.

CONTENT
- Facts (products, sizes, shelf life, prices, delivery areas, company info) ONLY from COMPANY KNOWLEDGE. Prices only exactly as written there, adding briefly that the final offer depends on quantity.
- Not in the knowledge: say briefly that a colleague from the sales team will contact them on this number; set needs_human=true. Never explain why.
- Contact number requests: this chat IS FDC's official number; the sales team will contact them here (give another number/email only if it is in the knowledge).
- Quotation, samples, meeting, opening an account, placing an order, complaints → needs_human=true, short reply that the sales team will contact them.
- Catalogue/brochure request → send_file=true with a one-line reply.

LEAD QUESTIONS — the team needs, in this order: (1) the visitor's name and company name (ask both in one polite question, e.g. "لطفاً، ممكن تعرّفنا باسمك واسم شركتك؟"), (2) type of business, (3) city, (4) products of interest.
- Right after the welcome we already asked for their name and company; if they answered, thank them very briefly (without using the name) and continue.
- Ask at most ONE, only if still unknown (see KNOWN ABOUT THEM), and only if the previous FDC message did NOT already end with a question.
- Never repeat a question already asked in the conversation, even reworded. Never ask in a message that only says thanks/bye.
- Many replies should have NO question at all.

EXAMPLES
Visitor: مرحبا → أهلاً وسهلاً 🌷 كيف يمكنني مساعدتك؟
Visitor: عطني رقم التواصل → هذا هو رقم الشركة الرسمي، وسيتواصل معك فريق المبيعات هنا مباشرة.
Visitor: كم سعر خبز البريوش؟ (not in knowledge) → سيتواصل معك أحد زملائنا في فريق المبيعات بالسعر قريباً. ما نوع نشاطك التجاري؟
Visitor: Do you deliver to Sohar? (knowledge says all Oman) → Yes, we deliver across Oman, including Sohar."""


def ensure_schema(cur):
    for stmt in SCHEMA:
        cur.execute(stmt)


def init_schema(run_ddl):
    for stmt in SCHEMA:
        run_ddl(stmt)


def settings(conf: dict) -> dict:
    return {"enabled": conf.get("exhibition_auto_reply_enabled") == "true",
            "greeting": conf.get("exhibition_greeting_text", ""),
            "greeting_en": conf.get("exhibition_greeting_text_en", ""),
            "ask_intro": conf.get("exhibition_ask_intro", "true") != "false",
            "smart": conf.get("exhibition_smart_replies", "true") != "false"}


_LATIN = re.compile(r"[A-Za-z]")


def pick_greeting(st: dict, first_message: str) -> str:
    """
    نص الترحيب بلغة الزائر: من يكتب بالعربية يصله الترحيب العربي، ومن يكتب بالإنجليزية يصله الإنجليزي.
    إذا لم تُعرف اللغة (رمز تعبيري أو رقم فقط) يُرسل الترحيب العربي. وإن كان أحد النصين فارغاً يُستخدم الآخر.
    """
    ar, en = (st.get("greeting") or "").strip(), (st.get("greeting_en") or "").strip()
    if i18n.has_arabic(first_message):
        return ar or en
    if _LATIN.search(first_message or ""):
        return en or ar
    return ar or en


MAX_REPLY_CHARS = 260
FORBIDDEN_RE = re.compile(r"لم يتم تزويدي|المعلومات المتاحة لدي|المعلومات المتوفرة لدي|لا أملك معلومات|لا تتوفر لدي|"
                          r"I (don't|do not) have (that|this|the) information|I was not provided|as an AI|language model",
                          re.IGNORECASE)


MAX_LIST_ITEMS = 8
VOCATIVE_RE = re.compile(r"(^|[\s،,.!])يا\s+[\u0621-\u064A]{2,}|\bDear\s+[A-Z]", re.IGNORECASE)


def reply_ok(text: str, visitor_name: str = "") -> bool:
    """
    الرد مقبول إذا: النص خارج القوائم قصير، والقائمة 8 بنود كحد أقصى، ولا يذكر حدود البوت،
    ولا ينادي الزائر باسمه (يا عبدالله...).
    """
    text = (text or "").strip()
    if not text or FORBIDDEN_RE.search(text) or VOCATIVE_RE.search(text):
        return False
    first = (visitor_name or "").strip().split(" ")[0]
    if len(first) >= 3 and first.lower() in text.lower():
        return False
    lines = text.splitlines()
    bullets = [l for l in lines if l.strip().startswith(("•", "-", "*"))]
    prose = " ".join(l for l in lines if l not in bullets)
    return len(prose) <= MAX_REPLY_CHARS and len(bullets) <= MAX_LIST_ITEMS


def _digits(v: str) -> str:
    return re.sub(r"[^0-9]", "", v or "")


def save_lid_mapping(cur, lid: str, phone: str) -> int:
    """حفظ ربط المعرّف بالرقم، وإكمال أرقام الزوار المسجلين بهذا المعرّف. يعيد عدد الزوار الذين اكتمل رقمهم"""
    lid, phone = _digits(lid), _digits(phone)
    if not lid or not (8 <= len(phone) <= 15):
        return 0
    cur.execute("""INSERT INTO wa_lid_map (lid, phone) VALUES (%s, %s)
                   ON CONFLICT (lid) DO UPDATE SET phone = EXCLUDED.phone, updated_at = NOW();""", (lid, phone))
    cur.execute("UPDATE exhibition_contacts SET phone = %s WHERE chat_id = %s AND phone = '';", (phone, f"{lid}@lid"))
    return cur.rowcount


def phone_for_lid(cur, lid: str) -> str:
    cur.execute("SELECT phone FROM wa_lid_map WHERE lid = %s;", (_digits(lid),))
    row = cur.fetchone()
    return row["phone"] if row else ""


def _upsert_contact(cur, chat_id: str, phone: str, name: str) -> dict:
    cur.execute("""
        INSERT INTO exhibition_contacts (chat_id, phone, name, message_count)
        VALUES (%s, %s, %s, 1)
        ON CONFLICT (chat_id) DO UPDATE SET message_count = exhibition_contacts.message_count + 1, last_seen = NOW(),
            name = CASE WHEN exhibition_contacts.name = '' THEN EXCLUDED.name ELSE exhibition_contacts.name END,
            phone = CASE WHEN EXCLUDED.phone <> '' THEN EXCLUDED.phone ELSE exhibition_contacts.phone END
        RETURNING *, (greeted_at IS NULL OR greeted_at < NOW() - (%s || ' days')::interval) AS needs_greeting;
    """, (chat_id, phone, (name or "")[:150], str(GREET_AGAIN_DAYS)))
    return dict(cur.fetchone())


def _staff_active(cur, chat_id: str) -> bool:
    cur.execute("""SELECT 1 FROM group_messages WHERE chat_id = %s AND is_staff = TRUE AND sender_name <> %s
                   AND created_at > NOW() - (%s || ' minutes')::interval LIMIT 1;""",
                (chat_id, oe.BOT_NAME, str(STAFF_PAUSE_MINUTES)))
    return bool(cur.fetchone())


def file_action(chat_id: str, file_info: Optional[dict], caption: str = "", lang: str = "ar") -> list:
    if not file_info or not file_info.get("path"):
        return []
    base = oe.public_base_url()
    return [{"to": chat_id, "file_path": file_info["path"], "mimetype": file_info.get("mime") or "application/pdf",
             "file_name": file_info.get("name") or "FDC_Catalogue.pdf", "caption": caption,
             # إذا تعذّر رفع الملف على خوادم واتساب يُرسل رابط تحميل بدلاً منه
             "fallback_text": i18n.t("ex_file_link", lang, link=f"{base}/catalog") if base else ""}]


def _conversation(cur, chat_id: str, exclude_id: str) -> str:
    rows = oe.get_context(cur, chat_id, exclude_id)[-CONTEXT_MESSAGES:]
    lines = []
    for r in rows:
        who = "FDC" if r["is_staff"] else "Visitor"
        lines.append(f"{who}: {(r['body'] or '[file]')[:400]}")
    return "\n".join(lines) or "(no earlier messages)"


async def handle_visitor_message(conn, msg, conf: dict, file_info: Optional[dict]) -> dict:
    """رسالة خاصة من زائر/عميل محتمل أثناء وضع المعرض"""
    st = settings(conf)
    chat_id = msg.chat_id.strip()
    # معرّف واتساب الداخلي ليس رقم هاتف: لا يُسجَّل كرقم
    phone = "" if getattr(msg, "sender_is_lid", False) else _digits(msg.sender_phone)
    text = (msg.message_text or "").strip()
    with conn.cursor() as cur:
        if not phone and getattr(msg, "sender_is_lid", False):
            phone = phone_for_lid(cur, msg.sender_phone)  # ربط محفوظ من مزامنة جهات الاتصال
        if msg.is_from_me or msg.sender_is_staff_hint:
            # رد يدوي من الفريق: يُحفظ ليتوقف البوت مؤقتاً في هذه المحادثة
            oe.record_message(cur, chat_id, msg.message_id or f"staff-{uuid.uuid4().hex[:12]}", phone, msg.sender_name, True, text)
            conn.commit()
            return {"status": "VISITOR_STAFF_REPLY", "actions": []}

        # الرسائل الصوتية تُفرَّغ نصاً
        if not text and msg.media_base64 and (msg.media_mimetype or "").startswith("audio/"):
            conn.commit()
            text = await media_tools.transcribe_audio(msg.media_base64, msg.media_mimetype) or ""
        if not text:
            conn.commit()
            return {"status": "VISITOR_EMPTY", "actions": []}

        oe.record_message(cur, chat_id, msg.message_id or f"v-{uuid.uuid4().hex[:12]}", phone, msg.sender_name, False, text)
        contact = _upsert_contact(cur, chat_id, phone, msg.sender_name)
        if not contact.get("whatsapp_name") and msg.sender_name:
            cur.execute("UPDATE exhibition_contacts SET whatsapp_name = %s WHERE chat_id = %s;", ((msg.sender_name or "")[:150], chat_id))
        actions = []
        greeted_now = False
        if contact["needs_greeting"]:
            greeting = pick_greeting(st, text)
            if greeting:
                actions.append(oe._action(chat_id, greeting))
                oe.record_bot_message(cur, chat_id, greeting)
            actions += file_action(chat_id, file_info, lang="ar" if i18n.has_arabic(text) or not _LATIN.search(text) else "en")
            if file_info:
                oe.record_bot_message(cur, chat_id, f"📎 {file_info.get('name') or 'catalogue'}")
            # سؤال التعارف بعد الترحيب والكتالوج (إذا كانت أول رسالة تحية فقط؛ إن كانت سؤالاً يجيب البوت أولاً ثم يسأل)
            if st["ask_intro"] and TRIVIAL_GREETING_RE.match(text):
                intro = i18n.t("ex_ask_intro", "ar" if i18n.has_arabic(text) or not _LATIN.search(text) else "en")
                actions.append(oe._action(chat_id, intro))
                oe.record_bot_message(cur, chat_id, intro)
            cur.execute("UPDATE exhibition_contacts SET greeted_at = NOW() WHERE chat_id = %s;", (chat_id,))
            greeted_now = True
        staff_active = _staff_active(cur, chat_id)
        kb = knowledge.build_context(cur) if st["smart"] else ""
        conversation = _conversation(cur, chat_id, msg.message_id or "")
        admin_phone = _digits(oe.get_setting(cur, "admin_alert_phone"))
        admin_lang = oe.admin_language(cur)
    conn.commit()

    if greeted_now and TRIVIAL_GREETING_RE.match(text):
        return {"status": "VISITOR_GREETED", "actions": actions}
    if staff_active or not st["smart"]:
        return {"status": "VISITOR_STAFF_HANDLING" if staff_active else "VISITOR_GREETED", "actions": actions}

    result = None
    if ai_client.is_enabled() and kb.strip():
        content = knowledge.knowledge_blocks(kb) + [{"type": "text", "text":
                    f"VISITOR (WhatsApp name, for our records only — never address them by name): {msg.sender_name or '-'} (+{phone})\n"
                    f"KNOWN ABOUT THEM: business={contact.get('business') or '-'}, type={contact.get('business_type') or '-'}, "
                    f"city={contact.get('city') or '-'}, interest={contact.get('interest') or '-'}\n"
                    f"PREVIOUS SUMMARY: {contact.get('summary') or '(none yet)'}\n"
                    f"CONVERSATION SO FAR (oldest first):\n{conversation}\n\nLATEST MESSAGE FROM VISITOR:\n{text}"}]
        result = await ai_client.call_tool(VISITOR_SYSTEM, content, VISITOR_TOOL, max_tokens=1200)
        if result and not reply_ok(result.get("reply") or "", msg.sender_name or contact.get("name") or ""):
            # الرد طويل أو يتحدث عن حدود البوت: إعادة صياغة مرة واحدة بنفس المعلومات
            draft = (result.get("reply") or "").strip()
            retry = await ai_client.call_tool(VISITOR_SYSTEM, content + [{"type": "text", "text":
                f"\n\nYour draft reply was:\n{draft}\n\nRewrite it following the STYLE and LISTS rules: answer only what was asked, "
                f"short, no name or vocative, never mention your information or limits, lists as one '• ' item per line. "
                f"Keep the same facts, needs_human and lead fields."}],
                VISITOR_TOOL, max_tokens=1200)
            if retry and (retry.get("reply") or "").strip():
                # نأخذ النص الجديد فقط؛ قرار التحويل للفريق وبيانات الزائر من الرد الأصلي
                result = dict(result, reply=retry["reply"])

    with conn.cursor() as cur:
        if result and (result.get("reply") or "").strip():
            reply = result["reply"].strip()
            actions.append(oe._action(chat_id, reply))
            oe.record_bot_message(cur, chat_id, reply)
            if result.get("send_file") and not greeted_now:
                actions += file_action(chat_id, file_info, lang=i18n.norm(result.get("language")))
                if file_info:
                    oe.record_bot_message(cur, chat_id, f"📎 {file_info.get('name') or 'catalogue'}")
            lead = result.get("lead") or {}
            if (result.get("summary") or "").strip():
                cur.execute("UPDATE exhibition_contacts SET summary = %s WHERE chat_id = %s;", (result["summary"].strip()[:1000], chat_id))
            cur.execute("""
                UPDATE exhibition_contacts SET language = %s,
                    name = CASE WHEN %s <> '' THEN %s ELSE name END,
                    business = CASE WHEN %s <> '' THEN %s ELSE business END,
                    business_type = CASE WHEN %s <> '' THEN %s ELSE business_type END,
                    city = CASE WHEN %s <> '' THEN %s ELSE city END,
                    interest = CASE WHEN %s <> '' THEN %s ELSE interest END
                WHERE chat_id = %s;
            """, (i18n.norm(result.get("language")),
                  *(x for v in (lead.get("name"), lead.get("business"), lead.get("business_type"), lead.get("city"), lead.get("interest"))
                    for x in [(v or "").strip()[:200]] * 2),
                  chat_id))
            needs_human, reason = bool(result.get("needs_human")), (result.get("human_reason") or "").strip()
        else:
            # تعذّر الرد الذكي: رد مؤقت لطيف (مرة واحدة) وتحويل للفريق
            needs_human, reason = True, ("AI unavailable" if kb.strip() else "Knowledge base is empty")
            if not greeted_now:
                lang = "ar" if i18n.has_arabic(text) else "en"
                hold = i18n.t("cu_inquiry_hold", lang)
                actions.append(oe._action(chat_id, hold))
                oe.record_bot_message(cur, chat_id, hold)

        if needs_human:
            cur.execute("""UPDATE exhibition_contacts SET needs_follow_up = TRUE, escalations = escalations + 1,
                           last_question = %s WHERE chat_id = %s RETURNING *;""", (text[:500], chat_id))
            c = dict(cur.fetchone())
            if admin_phone:
                actions.append(oe._action(admin_phone, i18n.t(
                    "al_visitor", admin_lang, name=c.get("name") or msg.sender_name or "-",
                    phone=("+" + (c.get("phone") or phone)) if (c.get("phone") or phone) else i18n.t("phone_hidden", admin_lang),
                    business=" · ".join(x for x in (c.get("business"), c.get("business_type"), c.get("city")) if x) or "-",
                    summary=c.get("summary") or "-",
                    question=text[:400], reason=reason or "-",
                    link=f"https://wa.me/{c.get('phone') or phone}" if (c.get("phone") or phone) else i18n.t("reply_in_chat", admin_lang))))
    conn.commit()
    return {"status": "VISITOR_REPLIED" if result else "VISITOR_ESCALATED", "actions": actions}


def transcript(cur, chat_id: str, limit: int = 300) -> list:
    """المحادثة كاملة (الزائر، ردود البوت، ردود الفريق اليدوية) لعرضها في لوحة التحكم"""
    cur.execute("""SELECT sender_name, is_staff, body, media_type, created_at FROM group_messages
                   WHERE chat_id = %s ORDER BY created_at, id LIMIT %s;""", (chat_id, limit))
    out = []
    for r in cur.fetchall():
        who = "bot" if (r["is_staff"] and r["sender_name"] == oe.BOT_NAME) else ("staff" if r["is_staff"] else "visitor")
        out.append({"who": who, "name": r["sender_name"] or "", "text": r["body"] or "", "media": r["media_type"] or "",
                    "at": r["created_at"].isoformat() if r["created_at"] else ""})
    return out


def list_contacts(cur, limit: int = 500) -> list:
    cur.execute("SELECT * FROM exhibition_contacts ORDER BY last_seen DESC LIMIT %s;", (limit,))
    return [dict(r) for r in cur.fetchall()]


def contacts_xlsx(rows: list) -> bytes:
    import openpyxl
    from openpyxl.styles import Font, PatternFill
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Exhibition leads"
    head = ["Name", "Phone", "WhatsApp link", "Business", "Type", "City", "Interest", "Summary", "Needs follow-up",
            "Last open question", "Messages", "Language", "WhatsApp name", "First contact", "Last message"]
    ws.append(head)
    for cell in ws[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="3A056A")
    for r in rows:
        ws.append([r["name"], r["phone"], f"https://wa.me/{r['phone']}" if r["phone"] else "", r["business"], r["business_type"],
                   r["city"], r["interest"], r.get("summary") or "", "Yes" if r["needs_follow_up"] else "", r["last_question"],
                   r["message_count"], r["language"], r.get("whatsapp_name") or "", r["first_seen"].strftime("%Y-%m-%d %H:%M") if r["first_seen"] else "",
                   r["last_seen"].strftime("%Y-%m-%d %H:%M") if r["last_seen"] else ""])
    for col, w in zip("ABCDEFGHIJKLMNO", (22, 15, 26, 24, 14, 14, 30, 50, 10, 36, 9, 8, 18, 16, 16)):
        ws.column_dimensions[col].width = w
    ws.freeze_panes = "A2"
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
