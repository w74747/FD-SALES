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
            "lead": {"type": "object", "properties": {
                "name": {"type": "string"}, "business": {"type": "string", "description": "Company/shop/restaurant name if mentioned"},
                "business_type": {"type": "string", "description": "e.g. restaurant, cafe, hotel, supermarket, distributor, catering"},
                "city": {"type": "string"}, "interest": {"type": "string", "description": "Products or needs they mentioned, short"}}},
        },
        "required": ["reply", "needs_human", "language"],
    },
}

VISITOR_SYSTEM = """You are a member of the sales team of Food Development Company (FDC, شركة تنمية الغذاء), an industrial bakery in Oman supplying restaurants, cafes, hotels, retailers and caterers. FDC is at an exhibition and visitors message this WhatsApp number (FDC's official number).

STYLE — strict:
- SHORT: 1–2 sentences, at most ~30 words. Never more than 3 short lines.
- Sound like a real person from the sales team: warm, natural, simple. Same language as the visitor (Gulf-friendly Arabic or simple English). No headings, no lists, at most one emoji and usually none.
- NEVER talk about yourself, your information, your limits or the system. Forbidden phrases include: "لم يتم تزويدي"، "المعلومات المتاحة لدي"، "لا أملك معلومات"، "سأتحقق"، "I don't have that information", "I was not provided", "as an AI".
- Do not repeat the visitor's name in every message (once at most), and don't repeat the welcome.

CONTENT:
- Facts (products, sizes, shelf life, prices, delivery areas, company info) ONLY from COMPANY KNOWLEDGE. Prices only exactly as written there, adding briefly that the final offer depends on quantity.
- If the answer is not in the knowledge: do not explain why. Say briefly that a colleague from the sales team will contact them on this number, set needs_human=true, and in the same message ask ONE of the lead questions below.
- Asked for a phone number/contact: this chat IS FDC's official number; say the sales team will contact them here (give another number/email only if it is in the knowledge).
- Quotation, samples, meeting, opening an account, placing an order, complaints → needs_human=true, short reply that the sales team will contact them, plus one lead question if still unknown.
- Catalogue/brochure request → send_file=true with a one-line reply.

LEAD QUESTIONS — the team needs: (1) type of business, (2) city, (3) products of interest. Ask ONE per message, only what is still unknown (see KNOWN ABOUT THEM and the conversation), naturally after answering. Don't ask in a message that only says thanks/bye.

EXAMPLES (tone and length):
Visitor: مرحبا → أهلاً وسهلاً 🌷 كيف أقدر أساعدك؟
Visitor: كم سعر خبز البريوش؟ (not in knowledge) → بيتواصل معك زميلنا من فريق المبيعات بالسعر قريباً. وش نوع نشاطك التجاري؟
Visitor: عطني رقم التواصل → هذا رقم الشركة الرسمي، وبيتواصل معك فريق المبيعات هنا مباشرة. في أي مدينة نشاطكم؟
Visitor: Do you deliver to Sohar? (knowledge says all Oman) → Yes, we deliver across Oman including Sohar. Which products are you interested in?"""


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


def reply_ok(text: str) -> bool:
    """الرد قصير ولا يذكر حدود البوت"""
    return bool(text.strip()) and len(text) <= MAX_REPLY_CHARS and not FORBIDDEN_RE.search(text)


def _digits(v: str) -> str:
    return re.sub(r"[^0-9]", "", v or "")


def _upsert_contact(cur, chat_id: str, phone: str, name: str) -> dict:
    cur.execute("""
        INSERT INTO exhibition_contacts (chat_id, phone, name, message_count)
        VALUES (%s, %s, %s, 1)
        ON CONFLICT (chat_id) DO UPDATE SET message_count = exhibition_contacts.message_count + 1, last_seen = NOW(),
            name = CASE WHEN exhibition_contacts.name = '' THEN EXCLUDED.name ELSE exhibition_contacts.name END,
            phone = CASE WHEN exhibition_contacts.phone = '' THEN EXCLUDED.phone ELSE exhibition_contacts.phone END
        RETURNING *, (greeted_at IS NULL OR greeted_at < NOW() - (%s || ' days')::interval) AS needs_greeting;
    """, (chat_id, phone, (name or "")[:150], str(GREET_AGAIN_DAYS)))
    return dict(cur.fetchone())


def _staff_active(cur, chat_id: str) -> bool:
    cur.execute("""SELECT 1 FROM group_messages WHERE chat_id = %s AND is_staff = TRUE AND sender_name <> %s
                   AND created_at > NOW() - (%s || ' minutes')::interval LIMIT 1;""",
                (chat_id, oe.BOT_NAME, str(STAFF_PAUSE_MINUTES)))
    return bool(cur.fetchone())


def file_action(chat_id: str, file_info: Optional[dict], caption: str = "") -> list:
    if not file_info or not file_info.get("path"):
        return []
    return [{"to": chat_id, "file_path": file_info["path"], "mimetype": file_info.get("mime") or "application/pdf",
             "file_name": file_info.get("name") or "FDC_Catalogue.pdf", "caption": caption}]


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
    phone = _digits(msg.sender_phone)
    text = (msg.message_text or "").strip()
    with conn.cursor() as cur:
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
        actions = []
        greeted_now = False
        if contact["needs_greeting"]:
            greeting = pick_greeting(st, text)
            if greeting:
                actions.append(oe._action(chat_id, greeting))
                oe.record_bot_message(cur, chat_id, greeting)
            actions += file_action(chat_id, file_info)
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
                    f"VISITOR: {msg.sender_name or '-'} (+{phone})\n"
                    f"KNOWN ABOUT THEM: business={contact.get('business') or '-'}, type={contact.get('business_type') or '-'}, "
                    f"city={contact.get('city') or '-'}, interest={contact.get('interest') or '-'}\n"
                    f"CONVERSATION SO FAR (oldest first):\n{conversation}\n\nLATEST MESSAGE FROM VISITOR:\n{text}"}]
        result = await ai_client.call_tool(VISITOR_SYSTEM, content, VISITOR_TOOL, max_tokens=1200)
        if result and not reply_ok(result.get("reply") or ""):
            # الرد طويل أو يتحدث عن حدود البوت: إعادة صياغة مرة واحدة بنفس المعلومات
            draft = (result.get("reply") or "").strip()
            retry = await ai_client.call_tool(VISITOR_SYSTEM, content + [{"type": "text", "text":
                f"\n\nYour draft reply was:\n{draft}\n\nRewrite it: at most 2 short sentences (~30 words), "
                f"never mention your information or limits, keep the same facts, needs_human and lead fields."}],
                VISITOR_TOOL, max_tokens=1200)
            if retry and (retry.get("reply") or "").strip():
                result = retry

    with conn.cursor() as cur:
        if result and (result.get("reply") or "").strip():
            reply = result["reply"].strip()
            actions.append(oe._action(chat_id, reply))
            oe.record_bot_message(cur, chat_id, reply)
            if result.get("send_file") and not greeted_now:
                actions += file_action(chat_id, file_info)
            lead = result.get("lead") or {}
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
                    "al_visitor", admin_lang, name=c.get("name") or msg.sender_name or "-", phone=phone,
                    business=" · ".join(x for x in (c.get("business"), c.get("business_type"), c.get("city")) if x) or "-",
                    question=text[:400], reason=reason or "-", link=f"https://wa.me/{phone}" if phone else "-")))
    conn.commit()
    return {"status": "VISITOR_REPLIED" if result else "VISITOR_ESCALATED", "actions": actions}


def list_contacts(cur, limit: int = 500) -> list:
    cur.execute("SELECT * FROM exhibition_contacts ORDER BY last_seen DESC LIMIT %s;", (limit,))
    return [dict(r) for r in cur.fetchall()]


def contacts_xlsx(rows: list) -> bytes:
    import openpyxl
    from openpyxl.styles import Font, PatternFill
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Exhibition leads"
    head = ["Name", "Phone", "WhatsApp link", "Business", "Type", "City", "Interest", "Needs follow-up",
            "Last open question", "Messages", "Language", "First contact", "Last message"]
    ws.append(head)
    for cell in ws[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="3A056A")
    for r in rows:
        ws.append([r["name"], r["phone"], f"https://wa.me/{r['phone']}" if r["phone"] else "", r["business"], r["business_type"],
                   r["city"], r["interest"], "Yes" if r["needs_follow_up"] else "", r["last_question"], r["message_count"],
                   r["language"], r["first_seen"].strftime("%Y-%m-%d %H:%M") if r["first_seen"] else "",
                   r["last_seen"].strftime("%Y-%m-%d %H:%M") if r["last_seen"] else ""])
    for col, w in zip("ABCDEFGHIJKLM", (22, 15, 26, 24, 14, 14, 34, 10, 40, 9, 8, 16, 16)):
        ws.column_dimensions[col].width = w
    ws.freeze_panes = "A2"
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
