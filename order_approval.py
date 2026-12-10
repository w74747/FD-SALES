"""
مسار اعتماد الطلبات قبل وصولها للوجستيك.

الدورة:
1. العميل يرسل الطلب في مجموعته ← المحرك الذكي يفهمه (order_engine).
2. البوت يرسل تفاصيل الطلب لموظف إدخال البيانات (مجموعة أو رقم) بمرجع FD-رقم.
3. الموظف يُدخل الطلب في نظام الشركة ويردّ على رسالة البوت برقم الطلب (مرحلة "مُدخل").
4. بعد اعتماد قسم المالية يردّ الموظف على نفس الرسالة بـ «معتمد» (أو الرقم والاعتماد معاً).
   الاعتماد قد لا يكون بالترتيب: الرد على رسالة قديمة يُطابق طلبها عبر المرجع FD-رقم في الرسالة المقتبسة.
5. البوت يرسل الطلب لمسؤول اللوجستيك مع رقم الطلب والحالة (معتمد).

التعديلات والإضافات والإلغاءات بعد الإرسال تمر بنفس المسار كرسالة «تحديث» مرتبطة برقم الطلب نفسه.
استثناء للسلامة: إلغاء طلب وصل اللوجستيك فعلاً يُبلَّغ للوجستيك فوراً بإيقاف التجهيز، ثم يُؤكَّد من إدخال البيانات.
"""
import json
import logging
import os
import re
from typing import Optional

import i18n
import mailer
import order_engine as oe

logger = logging.getLogger("fd-sales.order-approval")

REF_RE = re.compile(r"\bFD-(\d{1,9})\b", re.IGNORECASE)
# الرفض يُفحص قبل الاعتماد حتى لا تُفهم «غير معتمد» كاعتماد
REJECT_RE = re.compile(r"غير\s*معتمد|لم\s*يعتمد|لم\s*تعتمد|مرفوض|رفض|\breject(ed)?\b|\bdeclined?\b|\bnot\s+approved\b|❌", re.IGNORECASE)
APPROVE_RE = re.compile(r"معتمد|اعتمد|تم\s*الاعتماد|موافق(ة)?\s*المالية|\bapproved?\b|\bconfirmed\b|✅|👍", re.IGNORECASE)
# تأكيد تنفيذ الإلغاء في النظام
DONE_RE = re.compile(r"\bتم\b|ملغي|ملغى|الغي|ألغي|الغاء|إلغاء|\bdone\b|\bok(ay)?\b|\bcancel(l?ed)?\b", re.IGNORECASE)
# رقم الطلب في نظام الشركة: أرقام (3 فأكثر) مع بادئة حروف اختيارية، مثل 10234 أو SO-2026-00123
# يقبل صيغة نظام الشركة كما تظهر على الشاشة «BKLSO - 202602343» (بمسافات حول الشرطة) ويوحّدها إلى BKLSO-202602343
ERP_RE = re.compile(r"(?<![\w/.:-])((?:[A-Za-z]{2,8}\s*[-/#]?\s*)?\d{3,}(?:[-/]\d+)*)(?![\w/.:])")
_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "0123456789" * 2)

OPEN_STATUSES = ("awaiting", "entered")
def _kind(kind: str, lang: str) -> str:
    return i18n.t(f"kind_{kind}", lang)


def _state(status: str, lang: str) -> str:
    return i18n.t(f"st_{status}", lang)


def _digits(v: str) -> str:
    return re.sub(r"[^0-9]", "", v or "")


def _key(lines: list) -> list:
    """مقارنة الأسطر بالفرع والصنف والكمية والوحدة فقط (السعر لا يغيّر الطلب)"""
    return sorted((l["branch"], l["product"], round(float(l["quantity"]), 3), l["unit"]) for l in lines or [])


def is_data_entry_chat(target: str, chat_id: str, sender_phone: str) -> bool:
    """هل الرسالة قادمة من محادثة إدخال البيانات؟ (مجموعة: نفس المعرّف، رقم: محادثة خاصة من نفس الرقم)"""
    t = _digits(target)
    if not t:
        return False
    is_group_target = target.strip().endswith("@g.us") or "-" in target or len(t) > 15
    if is_group_target:
        return chat_id.endswith("@g.us") and _digits(chat_id) == t
    if chat_id.endswith("@g.us"):
        return False
    tail = t[-8:]
    return _digits(chat_id).endswith(tail) or _digits(sender_phone).endswith(tail)


def _customer(cur, customer_id: int) -> dict:
    cur.execute("SELECT id, company_name, brand_name, assigned_rep_id, language FROM customer_accounts WHERE id = %s;", (customer_id,))
    return dict(cur.fetchone())


def _instructions(kind: str, lang: str) -> str:
    return i18n.t({"cancel": "instr_cancel", "update": "instr_update"}.get(kind, "instr_new"), lang)


# ======================= 1) إرسال الطلب لإدخال البيانات =======================

def submit_change(cur, customer: dict, change: dict, entry_target: str, logistics_target: str) -> list:
    """يُستدعى بدل الإرسال المباشر للوجستيك عند تفعيل مسار إدخال البيانات"""
    cur.execute("SELECT * FROM order_batches WHERE id = %s FOR UPDATE;", (change["batch_id"],))
    batch = cur.fetchone()
    entry = batch["entry_snapshot"] or []
    after = change["after"]
    if _key(after) == _key(entry):
        return []  # لا جديد بالنسبة لإدخال البيانات (مثلاً إعادة إرسال نفس الجدول)
    kind = "new" if not entry else ("cancel" if not after else "update")

    cur.execute("""
        INSERT INTO order_submissions (batch_id, customer_id, kind, lines, prev_lines, erp_order_no)
        VALUES (%s, %s, %s, %s::jsonb, %s::jsonb, %s) RETURNING id;
    """, (change["batch_id"], customer["id"], kind, json.dumps(after), json.dumps(entry), batch["erp_order_no"]))
    sid = cur.fetchone()["id"]

    elang, llang = oe.data_entry_language(cur), oe.logistics_language(cur)
    extra = []
    if batch["erp_order_no"]:
        extra.append(i18n.t("order_no", elang, no=batch["erp_order_no"]))
    extra += oe.batch_meta_lines(batch, elang)
    extra += oe.review_lines(change.get("review"), elang)
    text = oe.format_logistics_message(customer, dict(change, snapshot=entry), ref=f"FD-{sid}", extra_lines=extra,
                                       footer=_instructions(kind, elang), lang=elang, cancel_note="cancel_note_entry")
    cur.execute("UPDATE order_submissions SET entry_message = %s WHERE id = %s;", (text, sid))
    cur.execute("UPDATE order_batches SET entry_snapshot = %s::jsonb, updated_at = NOW() WHERE id = %s;",
                (json.dumps(after), change["batch_id"]))
    actions = [oe._action(entry_target, text)]
    entry_emails = mailer.parse_recipients(oe.get_setting(cur, "data_entry_emails"))
    if entry_emails:
        # نسخة بالبريد لموظف الإدخال (الاعتماد يبقى بالرد في الواتساب أو من لوحة التحكم)
        mailer.queue(cur, entry_emails, *order_email(customer, change, kind, sid, batch["erp_order_no"], elang))

    # إلغاء طلب وصل اللوجستيك: إيقاف التجهيز فوراً دون انتظار إدخال البيانات
    dispatched = batch["dispatched_snapshot"] or []
    if kind == "cancel" and dispatched and logistics_target:
        hold = oe.format_logistics_message(
            customer, dict(change, snapshot=dispatched), ref=f"FD-{sid}",
            extra_lines=[i18n.t("order_no", llang, no=batch["erp_order_no"])] if batch["erp_order_no"] else None, lang=llang)
        actions.append(oe._action(logistics_target, hold))
        cur.execute("UPDATE order_batches SET dispatched_snapshot = '[]'::jsonb WHERE id = %s;", (change["batch_id"],))
    return actions


# ======================= 2) ردود موظف إدخال البيانات =======================

def _parse(text: str) -> dict:
    t = REF_RE.sub(" ", (text or "").translate(_DIGITS))
    erp = ERP_RE.search(t)
    rejected = bool(REJECT_RE.search(t))
    return {"erp": _normalize_erp(erp.group(1)) if erp else "", "rejected": rejected,
            "approved": (not rejected) and bool(APPROVE_RE.search(t)), "done": bool(DONE_RE.search(t)), "text": t.strip()}


def _is_reply(p: dict) -> bool:
    """
    هل الرسالة رد إجرائي على الطلب (رقم الطلب / معتمد / مرفوض / تم) أم نقاش عادي في المجموعة؟
    النقاش (أسئلة، استفسارات، جمل طويلة) يُتجاهل بصمت حتى لو كان رداً على رسالة الطلب.
    الرد الإجرائي قصير عادةً: «BKLSO-202602343»، «12345 معتمد»، «approved»، «تم الإلغاء».
    """
    if not (p["erp"] or p["approved"] or p["rejected"] or p["done"]):
        return False
    t = p["text"]
    if "?" in t or "؟" in t:
        return False
    rest = ERP_RE.sub(" ", t) if p["erp"] else t
    words = [w for w in re.split(r"[\s,.!:;|\-]+", rest) if w]
    return len(words) <= 6


def _normalize_erp(raw: str) -> str:
    """BKLSO - 202602343 / bklso202602343 / BKLSO 202602343 ← BKLSO-202602343"""
    m = re.fullmatch(r"([A-Za-z]{2,8})\s*[-/#]?\s*(\d.*)", raw.strip())
    return f"{m.group(1).upper()}-{m.group(2)}" if m else raw.strip()


def _open_submissions(cur) -> list:
    cur.execute("""
        SELECT s.*, c.company_name FROM order_submissions s JOIN customer_accounts c ON c.id = s.customer_id
        WHERE s.status IN ('awaiting', 'entered') ORDER BY s.id;
    """)
    return [dict(r) for r in cur.fetchall()]


def _submission_by_erp(cur, erp: str) -> Optional[dict]:
    """آخر طلب مسجّل بهذا الرقم من نظام الشركة (في الطلب أو في دفعة الطلب)"""
    if not erp:
        return None
    cur.execute("""
        SELECT s.*, c.company_name FROM order_submissions s
        JOIN customer_accounts c ON c.id = s.customer_id
        JOIN order_batches b ON b.id = s.batch_id
        WHERE upper(s.erp_order_no) = upper(%s) OR upper(b.erp_order_no) = upper(%s)
        ORDER BY (s.status IN ('awaiting', 'entered')) DESC, s.id DESC LIMIT 1;
    """, (erp, erp))
    row = cur.fetchone()
    return dict(row) if row else None


def _get_submission(cur, sid: int) -> Optional[dict]:
    cur.execute("""
        SELECT s.*, c.company_name FROM order_submissions s JOIN customer_accounts c ON c.id = s.customer_id
        WHERE s.id = %s;
    """, (sid,))
    row = cur.fetchone()
    return dict(row) if row else None


def handle_data_entry_message(conn, msg, logistics_target: str) -> dict:
    """رسالة في محادثة إدخال البيانات: ربطها بالطلب (من الرسالة المقتبسة) ثم تسجيل الرقم أو الاعتماد"""
    chat_id = msg.chat_id.strip()
    p = _parse(msg.message_text)
    by = f"data-entry:{msg.sender_name or msg.sender_phone}"[:150]
    actions = []
    with conn.cursor() as cur:
        lang = oe.data_entry_language(cur)
        ref = REF_RE.search((msg.quoted_text or "").translate(_DIGITS)) or REF_RE.search((msg.message_text or "").translate(_DIGITS))
        # الصمت هو الأصل: أي نقاش في المجموعة (حتى لو كان رداً على رسالة الطلب) لا يرد عليه البوت
        if not _is_reply(p):
            return {"status": "DATA_ENTRY_IGNORED", "actions": []}
        sub = _get_submission(cur, int(ref.group(1))) if ref else None
        if not sub and msg.quoted_text:
            # الموظف يرد على رسالته السابقة التي فيها رقم الطلب (مثلاً «BKLSO-202602343») بكلمة «معتمد»:
            # نربط الرد بالطلب عبر رقم النظام المسجّل
            sub = _submission_by_erp(cur, _parse(msg.quoted_text)["erp"])
        if not sub:
            open_subs = _open_submissions(cur)
            if len(open_subs) == 1 and not msg.quoted_text:
                sub = open_subs[0]
            elif open_subs:
                lst = "\n".join(f"• FD-{s['id']} | {s['company_name']} — {_kind(s['kind'], lang)}" for s in open_subs[:10])
                actions.append(oe._action(chat_id, i18n.t("de_which", lang, lst=lst)))
                return {"status": "DATA_ENTRY_AMBIGUOUS", "actions": actions}
            else:
                return {"status": "DATA_ENTRY_IGNORED", "actions": []}
        actions = process_reply(cur, sub, p, by, logistics_target, chat_id)
    conn.commit()
    return {"status": "DATA_ENTRY_PROCESSED", "submission_id": sub["id"], "actions": actions}


def process_reply(cur, sub: dict, p: dict, by: str, logistics_target: str, ack_to: str) -> list:
    tag = f"FD-{sub['id']} | {sub['company_name']}"
    lang = oe.data_entry_language(cur)
    ack = lambda key, **kw: [oe._action(ack_to, i18n.t(key, lang, tag=tag, **kw))] if ack_to else []

    if sub["status"] == "approved":
        return ack("de_already", no=sub["erp_order_no"] or "—")
    if sub["status"] in ("rejected", "superseded"):
        return ack("de_state", state=_state(sub["status"], lang))

    if sub["kind"] == "cancel" and (p["approved"] or p["done"] or p["rejected"] or p["erp"]):
        return approve_submission(cur, sub["id"], p["erp"], by, logistics_target, ack_to)

    if p["erp"]:
        _set_erp(cur, sub, p["erp"])
    if p["rejected"]:
        return reject_submission(cur, sub["id"], by, p["text"], ack_to)
    if p["approved"]:
        number = p["erp"] or sub["erp_order_no"] or _batch_erp(cur, sub["batch_id"])
        if not number:
            return ack("de_need_number")
        return approve_submission(cur, sub["id"], number, by, logistics_target, ack_to)
    if p["erp"]:
        cur.execute("""UPDATE order_submissions SET status = 'entered', entered_at = COALESCE(entered_at, NOW())
                       WHERE id = %s AND status IN ('awaiting', 'entered');""", (sub["id"],))
        return ack("de_entered", no=p["erp"])
    return ack("de_unclear")


def _batch_erp(cur, batch_id: int) -> str:
    cur.execute("SELECT erp_order_no FROM order_batches WHERE id = %s;", (batch_id,))
    row = cur.fetchone()
    return (row["erp_order_no"] or "") if row else ""


def _set_erp(cur, sub: dict, number: str):
    number = number.strip()[:60]
    cur.execute("UPDATE order_submissions SET erp_order_no = %s WHERE id = %s;", (number, sub["id"]))
    cur.execute("UPDATE order_batches SET erp_order_no = %s WHERE id = %s;", (number, sub["batch_id"]))
    sub["erp_order_no"] = number


def approve_submission(cur, sid: int, number: str, by: str, logistics_target: str, ack_to: str = "") -> list:
    """اعتماد المالية: إرسال الطلب للوجستيك برقم الطلب والحالة. يُستخدم من الواتساب ومن لوحة التحكم."""
    sub = _get_submission(cur, sid)
    if not sub:
        return []
    tag = f"FD-{sid} | {sub['company_name']}"
    lang, llang = oe.data_entry_language(cur), oe.logistics_language(cur)
    ack = lambda key, **kw: [oe._action(ack_to, i18n.t(key, lang, tag=tag, **kw))] if ack_to else []
    if sub["status"] not in OPEN_STATUSES:
        return ack("de_state", state=_state(sub["status"], lang))
    number = (number or sub["erp_order_no"] or _batch_erp(cur, sub["batch_id"]) or "").strip()[:60]

    # اعتماد متأخر لنسخة أقدم بعد اعتماد تحديث أحدث لنفس الطلب: لا نُرجع اللوجستيك لنسخة قديمة
    cur.execute("SELECT id FROM order_submissions WHERE batch_id = %s AND id > %s AND status = 'approved' LIMIT 1;",
                (sub["batch_id"], sid))
    newer = cur.fetchone()
    if newer:
        cur.execute("UPDATE order_submissions SET status = 'superseded', resolved_by = %s, resolved_at = NOW() WHERE id = %s;",
                    (by, sid))
        return ack("de_newer", newer=newer["id"])

    cur.execute("""
        UPDATE order_submissions SET status = 'approved', erp_order_no = NULLIF(%s, ''), resolved_by = %s, resolved_at = NOW(),
               entered_at = COALESCE(entered_at, NOW())
        WHERE id = %s AND status IN ('awaiting', 'entered') RETURNING id;
    """, (number, by, sid))
    if not cur.fetchone():
        return []  # اعتُمد للتو من طرف آخر
    # النسخ الأقدم المفتوحة لنفس الطلب أصبحت ضمن هذه النسخة (كل نسخة تحمل الطلب كاملاً)
    cur.execute("""UPDATE order_submissions SET status = 'superseded', resolved_by = %s, resolved_at = NOW()
                   WHERE batch_id = %s AND id < %s AND status IN ('awaiting', 'entered');""", (by, sub["batch_id"], sid))

    cur.execute("SELECT * FROM order_batches WHERE id = %s FOR UPDATE;", (sub["batch_id"],))
    batch = cur.fetchone()
    if number:
        cur.execute("UPDATE order_batches SET erp_order_no = %s WHERE id = %s;", (number, sub["batch_id"]))
    lines, dispatched = sub["lines"] or [], batch["dispatched_snapshot"] or []
    customer = _customer(cur, sub["customer_id"])

    if oe.logistics_mode(cur) == "digest":
        # الطلبات المعتمدة تُجمع وتُرسل للوجستيك في ملخص واحد (رقم الطلب + العميل + الحالة) في المواعيد المحددة
        if _key(lines) == _key(dispatched):
            cur.execute("UPDATE order_submissions SET logistics_sent_at = NOW() WHERE id = %s;", (sid,))
        if sub["kind"] == "cancel":
            return ack("de_cancel_ok_log" if dispatched == [] and logistics_target else "de_cancel_ok")
        if not logistics_target:
            return ack("de_no_logistics", no=number)
        return ack("de_queued", no=number, time=oe.next_digest_label(cur))

    actions, sent = [], False
    if _key(lines) != _key(dispatched):
        if logistics_target:
            change = {"after": lines, "snapshot": dispatched, "delivery_date": batch["delivery_date"],
                      "batch_id": batch["id"], "totals": oe.lines_totals(cur, lines)}
            status = i18n.t("cancel_confirmed_tag" if not lines else "approved_tag", llang)
            text = oe.format_logistics_message(customer, change, ref=f"FD-{sid}", lang=llang,
                                               extra_lines=[i18n.t("order_no", llang, no=number or "—") + f"  |  {status}"])
            actions.append(oe._action(logistics_target, text))
            sent = True
        cur.execute("UPDATE order_batches SET dispatched_snapshot = %s::jsonb, updated_at = NOW() WHERE id = %s;",
                    (json.dumps(lines), batch["id"]))
    if sent:
        cur.execute("UPDATE order_submissions SET logistics_sent_at = NOW() WHERE id = %s;", (sid,))

    if sub["kind"] == "cancel":
        actions += ack("de_cancel_ok_log" if (sent or dispatched == []) and logistics_target else "de_cancel_ok")
    elif sent:
        actions += ack("de_sent", no=number)
    elif not logistics_target:
        actions += ack("de_no_logistics", no=number)
    else:
        actions += ack("de_nochange", no=number)
    return actions


def reject_submission(cur, sid: int, by: str, reason: str = "", ack_to: str = "") -> list:
    """المالية لم تعتمد الطلب: لا يُرسل للوجستيك، ويُنبَّه المندوب/مسؤول النظام"""
    sub = _get_submission(cur, sid)
    if not sub or sub["status"] not in OPEN_STATUSES:
        return []
    cur.execute("""UPDATE order_submissions SET status = 'rejected', resolved_by = %s, resolved_at = NOW(), note = %s
                   WHERE id = %s AND status IN ('awaiting', 'entered') RETURNING id;""", (by, (reason or "")[:500], sid))
    if not cur.fetchone():
        return []
    tag = f"FD-{sid} | {sub['company_name']}"
    lang = oe.data_entry_language(cur)
    actions = [oe._action(ack_to, i18n.t("de_rejected", lang, tag=tag))] if ack_to else []
    customer = _customer(cur, sub["customer_id"])
    alert, alang = oe.alert_target_lang(cur, customer)
    if alert:
        actions.append(oe._action(alert, i18n.t(
            "al_rejected", alang, company=sub["company_name"], sid=sid,
            no=i18n.t("al_rejected_no", alang, no=sub["erp_order_no"]) if sub["erp_order_no"] else "",
            note=i18n.t("al_note", alang, text=reason) if reason else "")))
    return actions


def list_submissions(cur, scope: str = "open", limit: int = 100) -> list:
    where = "s.status IN ('awaiting', 'entered')" if scope == "open" else "TRUE"
    cur.execute(f"""
        SELECT s.id, s.batch_id, s.kind, s.status, s.erp_order_no, s.lines, s.prev_lines, s.resolved_by, s.note,
               s.created_at, s.entered_at, s.resolved_at, s.logistics_sent_at, b.delivery_date, c.company_name, c.brand_name
        FROM order_submissions s JOIN order_batches b ON b.id = s.batch_id JOIN customer_accounts c ON c.id = s.customer_id
        WHERE {where} ORDER BY s.id DESC LIMIT %s;
    """, (max(1, min(limit, 300)),))
    return [dict(r) for r in cur.fetchall()]


# ======================= 3) ملخص الطلبات المعتمدة للوجستيك =======================

def digest_items(cur) -> list:
    """الطلبات المعتمدة التي لم تُبلَّغ للوجستيك بعد: آخر نسخة معتمدة لكل طلبية"""
    cur.execute("""
        SELECT DISTINCT ON (s.batch_id) s.id, s.batch_id, s.kind, s.lines, s.erp_order_no, b.erp_order_no AS batch_erp, b.order_type,
               b.delivery_date, b.dispatched_snapshot, c.company_name, c.brand_name
        FROM order_submissions s JOIN order_batches b ON b.id = s.batch_id JOIN customer_accounts c ON c.id = s.customer_id
        WHERE s.status = 'approved' AND s.logistics_sent_at IS NULL
        ORDER BY s.batch_id, s.id DESC;
    """)
    items = []
    for r in cur.fetchall():
        lines, known = r["lines"] or [], r["dispatched_snapshot"] or []
        if _key(lines) == _key(known):
            state = None  # لا جديد للوجستيك (مثل إلغاء أُبلغ فوراً)
        elif not lines:
            state = "cancelled"
        else:
            state = "updated" if known else "approved"
        items.append({**dict(r), "state": state, "order_no": r["erp_order_no"] or r["batch_erp"] or "—"})
    return sorted(items, key=lambda x: (x["delivery_date"], x["company_name"]))


def build_digest(cur, lang: str) -> tuple:
    """(نص الرسالة، العناصر)؛ النص فارغ إذا لا يوجد ما يُبلَّغ"""
    items = digest_items(cur)
    to_send = [i for i in items if i["state"]]
    if not to_send:
        return "", items
    T = lambda key, **kw: i18n.t(key, lang, **kw)
    rows = []
    for n, i in enumerate(to_send, 1):
        name = i["company_name"] + (f" ({i['brand_name']})" if i.get("brand_name") else "")
        if i.get("order_type") == "cash":
            name += f" — {i18n.t('mo_type_cash', lang)}"
        rows.append(f"{n}. *{name}* — {i['order_no']}\n    {T('dg_delivery')} {i18n.fmt_date(i['delivery_date'], lang)} — {T('dg_' + i['state'])}")
    text = (f"{T('dg_title', date=i18n.fmt_date(oe.now_local().date(), lang))}\n{T('dg_count', n=len(to_send))}\n"
            "----------------------------------------\n" + "\n".join(rows) +
            "\n----------------------------------------\n" + T("dg_footer"))
    return text, items


def send_digest(cur, logistics_target: str) -> list:
    """
    يبني الملخص ويرسله للوجستيك بالواتساب و/أو البريد، ويسجّل ما أُبلغ (لقطة الطلب) حتى لا يتكرر في الملخص التالي.
    """
    emails = mailer.parse_recipients(oe.get_setting(cur, "logistics_emails"))
    if not logistics_target and not emails:
        return []
    lang = oe.logistics_language(cur)
    text, items = build_digest(cur, lang)
    if text and emails:
        mailer.queue(cur, emails, *digest_email([i for i in items if i["state"]], lang))
    if text and logistics_target and oe.get_setting(cur, "logistics_pdf", "true") != "false":
        # ملف PDF مرتب للاستخدام الداخلي يُرفق بعد رسالة الملخص
        pdf_action = digest_pdf_action(cur, [i for i in items if i["state"]], pdf_language(cur), logistics_target)
    else:
        pdf_action = None
    if not logistics_target:
        text = ""
    for i in items:
        cur.execute("UPDATE order_batches SET dispatched_snapshot = %s::jsonb, updated_at = NOW() WHERE id = %s;",
                    (json.dumps(i["lines"] or []), i["batch_id"]))
        cur.execute("""UPDATE order_submissions SET logistics_sent_at = NOW()
                       WHERE batch_id = %s AND status = 'approved' AND logistics_sent_at IS NULL;""", (i["batch_id"],))
    actions = [oe._action(logistics_target, text)] if text else []
    if text and pdf_action:
        actions.append(pdf_action)
    return actions


DIGEST_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "uploads", "digests")


def pdf_language(cur) -> str:
    """لغة ملف PDF للوجستيك: الإنجليزية افتراضياً (مستقلة عن لغة رسائل الواتساب)"""
    return "ar" if oe.get_setting(cur, "logistics_pdf_language", "en") == "ar" else "en"


def digest_pdf_bytes(cur, items: list, lang: str) -> bytes:
    import logistics_pdf
    totals = {i["batch_id"]: oe.lines_totals(cur, i["lines"] or []) for i in items if i["lines"]}
    return logistics_pdf.build_pdf(items, lang, i18n.t("dg_footer", lang), totals, oe.now_local().replace(tzinfo=None))


def digest_pdf_action(cur, items: list, lang: str, target: str) -> Optional[dict]:
    """يبني ملف PDF للملخص ويحفظه مؤقتاً على القرص لإرساله؛ أي خطأ هنا لا يمنع إرسال الرسالة النصية"""
    try:
        data = digest_pdf_bytes(cur, items, lang)
        os.makedirs(DIGEST_DIR, exist_ok=True)
        name = f"FDC_Approved_Orders_{oe.now_local().strftime('%Y-%m-%d_%H%M')}.pdf"
        path = os.path.join(DIGEST_DIR, name)
        with open(path, "wb") as f:
            f.write(data)
        return {"to": target, "file_path": path, "mimetype": "application/pdf", "file_name": name}
    except Exception as e:
        logger.error(f"Digest PDF failed: {e}")
        return None


# ======================= 4) البريد الإلكتروني (Microsoft 365) =======================

def _lines_table(lines: list, rtl: bool) -> str:
    head = ("الفرع", "الصنف", "الكمية") if rtl else ("Branch", "Product", "Quantity")
    th = "".join(f'<th style="background:#f1ecf8;padding:6px 8px;border:1px solid #e3dcef;">{h}</th>' for h in head)
    rows = "".join(
        f'<tr><td style="padding:6px 8px;border:1px solid #eee;">{mailer.esc(l["branch"])}</td>'
        f'<td style="padding:6px 8px;border:1px solid #eee;" dir="ltr">{mailer.esc(l["product"])}</td>'
        f'<td style="padding:6px 8px;border:1px solid #eee;" dir="ltr">{oe._qty(l["quantity"])} {mailer.esc(l["unit"])}</td></tr>'
        for l in lines or [])
    return f'<table cellpadding="0" cellspacing="0" style="border-collapse:collapse;width:100%;font-size:13px;"><tr>{th}</tr>{rows}</table>'


def order_email(customer: dict, change: dict, kind: str, sid: int, erp: str, lang: str) -> tuple:
    """(الموضوع، HTML) لنسخة الطلب المرسلة لموظف الإدخال"""
    rtl = lang == "ar"
    name = customer["company_name"] + (f" ({customer['brand_name']})" if customer.get("brand_name") else "")
    T = lambda key, **kw: i18n.t(key, lang, **kw)
    subject = f"FD-{sid} | {_kind(kind, lang)} | {name} | {i18n.fmt_date(change['delivery_date'], lang)}"
    review = "".join(f'<p style="background:#fff4e0;border-right:3px solid #e89b16;padding:8px 10px;margin:10px 0;">{mailer.esc(x)}</p>'
                     for x in oe.review_lines(change.get("review"), lang))
    body = (f"<p><b>{mailer.esc(name)}</b><br>{mailer.esc(T('delivery'))} {mailer.esc(i18n.fmt_date(change['delivery_date'], lang))}"
            + (f"<br>{mailer.esc(T('order_no', no=erp))}" if erp else "") + "</p>" + review
            + (_lines_table(change["after"], rtl) if change["after"] else f"<p>{mailer.esc(T('cancel_note_entry'))}</p>")
            + f'<p style="color:#6b5f80;font-size:12px;margin-top:14px;">{mailer.esc(T("ref"))} FD-{sid} — {mailer.esc(T("em_entry_hint"))}</p>')
    return subject.replace("*", ""), mailer.wrap_html(subject.replace("*", ""), body.replace("*", ""), rtl)


def digest_email(items: list, lang: str) -> tuple:
    """(الموضوع، HTML، مرفقات) لملخص الطلبات المعتمدة: جدول مختصر + تفاصيل كل طلب + ملف Excel"""
    import io
    import openpyxl
    rtl = lang == "ar"
    T = lambda key, **kw: i18n.t(key, lang, **kw)
    today = i18n.fmt_date(oe.now_local().date(), lang)
    subject = T("dg_title", date=today).replace("*", "").replace("✅ ", "") + f" ({len(items)})"
    head = ("#", "العميل", "رقم الطلب", "التسليم", "الحالة") if rtl else ("#", "Customer", "Order No", "Delivery", "Status")
    th = "".join(f'<th style="background:#3A056A;color:#fff;padding:7px 8px;">{h}</th>' for h in head)
    rows, details = "", ""
    for n, i in enumerate(items, 1):
        name = i["company_name"] + (f" ({i['brand_name']})" if i.get("brand_name") else "")
        rows += (f'<tr><td style="padding:6px 8px;border:1px solid #eee;">{n}</td><td style="padding:6px 8px;border:1px solid #eee;">{mailer.esc(name)}</td>'
                 f'<td style="padding:6px 8px;border:1px solid #eee;" dir="ltr">{mailer.esc(i["order_no"])}</td>'
                 f'<td style="padding:6px 8px;border:1px solid #eee;">{mailer.esc(i18n.fmt_date(i["delivery_date"], lang))}</td>'
                 f'<td style="padding:6px 8px;border:1px solid #eee;">{mailer.esc(T("dg_" + i["state"]))}</td></tr>')
        if i["lines"]:
            details += f'<p style="margin:16px 0 6px;"><b>{n}. {mailer.esc(name)}</b> — <span dir="ltr">{mailer.esc(i["order_no"])}</span></p>' + _lines_table(i["lines"], rtl)
    body = (f'<table cellpadding="0" cellspacing="0" style="border-collapse:collapse;width:100%;font-size:13px;"><tr>{th}</tr>{rows}</table>'
            f'<p style="margin-top:16px;font-weight:bold;">{mailer.esc(T("dg_footer"))}</p>'
            + (f'<hr style="border:none;border-top:1px solid #eee;margin:18px 0;"><p style="color:#3A056A;font-weight:bold;">{mailer.esc(T("em_details"))}</p>{details}' if details else ""))
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Approved orders"
    ws.append(["Customer", "Order No", "Delivery date", "Status", "Branch", "Product", "Quantity", "Unit"])
    for i in items:
        for l in (i["lines"] or [{"branch": "", "product": "", "quantity": "", "unit": ""}]):
            ws.append([i["company_name"], i["order_no"], i["delivery_date"].strftime("%Y-%m-%d"), i18n.t("dg_" + i["state"], "en"),
                       l["branch"], l["product"], l["quantity"], l["unit"]])
    for col, w in zip("ABCDEFGH", (24, 20, 14, 18, 22, 34, 10, 10)):
        ws.column_dimensions[col].width = w
    buf = io.BytesIO()
    wb.save(buf)
    att = [{"name": f"FDC_approved_orders_{oe.now_local().strftime('%Y-%m-%d_%H%M')}.xlsx",
            "content_type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", "content": buf.getvalue()}]
    return subject, mailer.wrap_html(subject, body, rtl), att
