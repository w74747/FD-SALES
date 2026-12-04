"""
mailer.py — إرسال البريد عبر Microsoft 365

طريقتان (تُختار تلقائياً حسب المتغيرات المضبوطة في Railway):
1. Microsoft Graph (المفضلة): تطبيق مسجل في Microsoft Entra بصلاحية Mail.Send (Application).
   MS_TENANT_ID, MS_CLIENT_ID, MS_CLIENT_SECRET, MS_SENDER_EMAIL
2. SMTP (Outlook / smtp.office365.com): صندوق بريد مفعّل فيه SMTP AUTH.
   SMTP_HOST (افتراضياً smtp.office365.com), SMTP_PORT (587), SMTP_USER, SMTP_PASSWORD, SMTP_FROM (اختياري)

الرسائل تُحفظ أولاً في صندوق صادر (email_outbox) ثم تُرسل، فلا تضيع إذا فشل الإرسال مؤقتاً:
تُعاد المحاولة تلقائياً حتى 6 مرات.
"""
import asyncio
import base64
import json
import logging
import os
import re
import smtplib
import time
from email.message import EmailMessage
from typing import Optional

import httpx

logger = logging.getLogger("SalesCRM.mail")

SCHEMA = [
    """CREATE TABLE IF NOT EXISTS email_outbox (
        id SERIAL PRIMARY KEY,
        recipients TEXT NOT NULL,
        subject TEXT NOT NULL,
        html TEXT NOT NULL,
        attachments JSONB DEFAULT '[]'::jsonb,
        status VARCHAR(10) DEFAULT 'queued',
        attempts INTEGER DEFAULT 0,
        last_error TEXT DEFAULT '',
        created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
        sent_at TIMESTAMP WITH TIME ZONE
    );""",
    "CREATE INDEX IF NOT EXISTS idx_email_outbox_status ON email_outbox (status, id);",
]
MAX_ATTEMPTS = 6
EMAIL_RE = re.compile(r"^[^@\s,;]+@[^@\s,;]+\.[^@\s,;]+$")
_token = {"value": "", "exp": 0.0}


def init_schema(run_ddl):
    for stmt in SCHEMA:
        run_ddl(stmt)


def method() -> str:
    if all(os.getenv(k) for k in ("MS_TENANT_ID", "MS_CLIENT_ID", "MS_CLIENT_SECRET", "MS_SENDER_EMAIL")):
        return "graph"
    if os.getenv("SMTP_USER") and os.getenv("SMTP_PASSWORD"):
        return "smtp"
    return ""


def is_configured() -> bool:
    return bool(method())


def parse_recipients(raw: str) -> list:
    """قائمة عناوين مفصولة بفاصلة أو فاصلة منقوطة أو سطر جديد؛ تُرفض العناوين غير الصحيحة"""
    out = []
    for part in re.split(r"[,;\s]+", raw or ""):
        part = part.strip()
        if part and EMAIL_RE.match(part) and part.lower() not in [x.lower() for x in out]:
            out.append(part)
    return out


def queue(cur, recipients: list, subject: str, html: str, attachments: Optional[list] = None) -> Optional[int]:
    """حفظ الرسالة في الصندوق الصادر (تُرسل في دورة المجدول أو فوراً عبر flush)"""
    if not recipients:
        return None
    atts = [{"name": a["name"], "content_type": a.get("content_type") or "application/octet-stream",
             "b64": base64.b64encode(a["content"]).decode()} for a in (attachments or [])]
    cur.execute("""INSERT INTO email_outbox (recipients, subject, html, attachments) VALUES (%s, %s, %s, %s::jsonb) RETURNING id;""",
                (", ".join(recipients), subject[:500], html, json.dumps(atts)))
    return cur.fetchone()["id"]


async def _graph_token(client: httpx.AsyncClient) -> str:
    if _token["value"] and _token["exp"] > time.time() + 60:
        return _token["value"]
    resp = await client.post(
        f"https://login.microsoftonline.com/{os.getenv('MS_TENANT_ID')}/oauth2/v2.0/token",
        data={"client_id": os.getenv("MS_CLIENT_ID"), "client_secret": os.getenv("MS_CLIENT_SECRET"),
              "scope": "https://graph.microsoft.com/.default", "grant_type": "client_credentials"}, timeout=20)
    if resp.status_code != 200:
        raise RuntimeError(f"Microsoft sign-in failed {resp.status_code}: {resp.text[:200]}")
    data = resp.json()
    _token.update({"value": data["access_token"], "exp": time.time() + int(data.get("expires_in", 3600))})
    return _token["value"]


async def _send_graph(recipients: list, subject: str, html: str, attachments: list):
    sender = os.getenv("MS_SENDER_EMAIL")
    async with httpx.AsyncClient() as client:
        token = await _graph_token(client)
        message = {
            "subject": subject,
            "body": {"contentType": "HTML", "content": html},
            "toRecipients": [{"emailAddress": {"address": r}} for r in recipients],
            "attachments": [{"@odata.type": "#microsoft.graph.fileAttachment", "name": a["name"],
                             "contentType": a["content_type"], "contentBytes": a["b64"]} for a in attachments],
        }
        resp = await client.post(f"https://graph.microsoft.com/v1.0/users/{sender}/sendMail",
                                 headers={"Authorization": f"Bearer {token}"},
                                 json={"message": message, "saveToSentItems": True}, timeout=30)
        if resp.status_code not in (200, 202):
            raise RuntimeError(f"Graph sendMail {resp.status_code}: {resp.text[:300]}")


def _send_smtp_sync(recipients: list, subject: str, html: str, attachments: list):
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = os.getenv("SMTP_FROM") or os.getenv("SMTP_USER")
    msg["To"] = ", ".join(recipients)
    msg.set_content("This message is in HTML format.")
    msg.add_alternative(html, subtype="html")
    for a in attachments:
        maintype, _, subtype = a["content_type"].partition("/")
        msg.add_attachment(base64.b64decode(a["b64"]), maintype=maintype or "application",
                           subtype=subtype or "octet-stream", filename=a["name"])
    with smtplib.SMTP(os.getenv("SMTP_HOST", "smtp.office365.com"), int(os.getenv("SMTP_PORT", "587")), timeout=30) as s:
        s.starttls()
        s.login(os.getenv("SMTP_USER"), os.getenv("SMTP_PASSWORD"))
        s.send_message(msg)


async def send_now(recipients: list, subject: str, html: str, attachments: Optional[list] = None):
    """إرسال مباشر (يرفع استثناءً عند الفشل). attachments بصيغة الصندوق الصادر (b64)"""
    attachments = attachments or []
    how = method()
    if how == "graph":
        await _send_graph(recipients, subject, html, attachments)
    elif how == "smtp":
        await asyncio.to_thread(_send_smtp_sync, recipients, subject, html, attachments)
    else:
        raise RuntimeError("Email is not configured (set the MS_* or SMTP_* variables in Railway)")


async def flush(get_conn, limit: int = 20) -> int:
    """إرسال ما في الصندوق الصادر؛ يعيد عدد الرسائل المرسلة"""
    if not is_configured():
        return 0
    conn = get_conn()
    if not conn:
        return 0
    sent = 0
    try:
        with conn.cursor() as cur:
            cur.execute("""SELECT * FROM email_outbox WHERE status = 'queued' AND attempts < %s ORDER BY id LIMIT %s;""",
                        (MAX_ATTEMPTS, limit))
            rows = [dict(r) for r in cur.fetchall()]
        conn.commit()
        for r in rows:
            try:
                await send_now([x.strip() for x in r["recipients"].split(",") if x.strip()], r["subject"], r["html"],
                               r["attachments"] or [])
                status, err = "sent", ""
                sent += 1
            except Exception as e:
                status, err = ("failed" if r["attempts"] + 1 >= MAX_ATTEMPTS else "queued"), str(e)[:400]
                logger.error(f"[Mail] #{r['id']} failed: {err}")
            with conn.cursor() as cur:
                cur.execute("""UPDATE email_outbox SET status = %s, attempts = attempts + 1, last_error = %s,
                               sent_at = CASE WHEN %s = 'sent' THEN NOW() ELSE sent_at END WHERE id = %s;""",
                            (status, err, status, r["id"]))
            conn.commit()
    finally:
        conn.close()
    if sent:
        logger.info(f"[Mail] sent {sent} email(s)")
    return sent


def esc(v) -> str:
    return (str(v if v is not None else "")).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def wrap_html(title: str, body: str, rtl: bool) -> str:
    """قالب بريد بسيط بهوية FDC (يعمل في Outlook)"""
    d = "rtl" if rtl else "ltr"
    align = "right" if rtl else "left"
    return f"""<!DOCTYPE html><html dir="{d}"><body style="margin:0;padding:0;background:#f4f2f8;">
<table width="100%" cellpadding="0" cellspacing="0" style="background:#f4f2f8;padding:20px 0;"><tr><td align="center">
<table width="680" cellpadding="0" cellspacing="0" style="background:#ffffff;border:1px solid #e3dcef;font-family:Segoe UI,Tahoma,Arial,sans-serif;color:#1f1630;text-align:{align};" dir="{d}">
<tr><td style="background:#3A056A;color:#ffffff;padding:16px 22px;font-size:17px;font-weight:bold;">{esc(title)}</td></tr>
<tr><td style="padding:20px 22px;font-size:14px;line-height:1.6;">{body}</td></tr>
<tr><td style="padding:12px 22px;border-top:1px solid #eee;color:#8a7f9c;font-size:11px;">Food Development Company — FD-Sales</td></tr>
</table></td></tr></table></body></html>"""
