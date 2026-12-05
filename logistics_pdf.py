"""
logistics_pdf.py — ملف PDF لملخص الطلبات المعتمدة (للاستخدام الداخلي لفريق اللوجستيك)

يُرفق مع رسالة الملخص في الواتساب. يحتوي:
- ترويسة بشعار FDC، وقت الإصدار، عدد الطلبات والعملاء، والوزن التقريبي الإجمالي.
- جدول مختصر: العميل، رقم الطلب، التسليم، عدد الفروع، الحالة، وخانة «أُدرج في الخطة» للتأشير.
- تفاصيل كل طلب: الفروع والأصناف والكميات (والحبات/الوزن إن توفرت مواصفات المنتج).
يُبنى من HTML عبر WeasyPrint بنفس خطوط وهوية تقارير الإدارة.
"""
import logging
import os
from datetime import date, datetime
from typing import Optional

import i18n

logger = logging.getLogger("SalesCRM.logistics_pdf")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
FONTS_DIR = os.path.join(BASE_DIR, "fonts")
LOGO_PATH = os.path.join(BASE_DIR, "assets", "fdc-logo.png")

T = {
    "title": {"en": "Approved Orders — Delivery Plan", "ar": "الطلبات المعتمدة — خطة التوصيل"},
    "issued": {"en": "Issued", "ar": "صدر في"},
    "orders": {"en": "Orders", "ar": "الطلبات"},
    "customers": {"en": "Customers", "ar": "العملاء"},
    "weight": {"en": "Approx. weight", "ar": "الوزن التقريبي"},
    "summary": {"en": "Summary", "ar": "الملخص"},
    "details": {"en": "Order details", "ar": "تفاصيل الطلبات"},
    "customer": {"en": "Customer", "ar": "العميل"},
    "order_no": {"en": "Order No", "ar": "رقم الطلب"},
    "delivery": {"en": "Delivery", "ar": "التسليم"},
    "branches": {"en": "Branches", "ar": "الفروع"},
    "status": {"en": "Status", "ar": "الحالة"},
    "planned": {"en": "In plan", "ar": "في الخطة"},
    "branch": {"en": "Branch", "ar": "الفرع"},
    "product": {"en": "Product", "ar": "الصنف"},
    "qty": {"en": "Qty", "ar": "الكمية"},
    "unit": {"en": "Unit", "ar": "الوحدة"},
    "total": {"en": "Total", "ar": "الإجمالي"},
    "cancelled_note": {"en": "Order cancelled — remove from the plan.", "ar": "الطلب ملغي — يُحذف من الخطة."},
    "internal": {"en": "Food Development Company · Internal use", "ar": "شركة تنمية الغذاء · للاستخدام الداخلي"},
}
STATE_CLASS = {"approved": "ok", "updated": "warn", "cancelled": "crit"}


def _t(key: str, lang: str) -> str:
    return T[key]["ar" if lang == "ar" else "en"]


def _esc(v) -> str:
    return str(v if v is not None else "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _qty(v) -> str:
    f = float(v or 0)
    return str(int(f)) if f.is_integer() else f"{f:g}"


def _font_faces() -> str:
    import reports
    return reports.FONT_FACES.replace("url(/report-fonts/", f"url(file://{FONTS_DIR}/")


CSS = """
@page { size: A4; margin: 14mm 14mm 16mm;
  @bottom-left { content: "\\202A" counter(page) " / " counter(pages) "\\202C"; font: 400 7.5pt 'DC Mono', monospace; color: #6B7688; }
  @bottom-right { content: "__INTERNAL__"; font: 400 7.5pt 'DC Text', sans-serif; color: #6B7688; } }
* { box-sizing: border-box; }
body { margin: 0; font: 400 9.5pt/1.45 'DC Text', sans-serif; color: #0B1020; }
.head { display: flex; align-items: center; justify-content: space-between; border-bottom: 1.5pt solid #3A056A; padding-bottom: 4mm; }
.head img { height: 11mm; }
.head h1 { margin: 0; font: 700 15pt/1.3 'DC Display', sans-serif; color: #3A056A; }
.head .issued { font-size: 8.5pt; color: #414C61; margin-top: 1mm; }
.kpis { display: flex; gap: 4mm; margin: 5mm 0 4mm; }
.kpi { flex: 1; border: .75pt solid #DCE2EC; padding: 2.5mm 3.5mm; }
.kpi .v { font: 600 14pt/1.2 'DC Mono', monospace; color: #0B1020; }
.kpi .l { font-size: 8pt; color: #6B7688; }
h2 { font: 700 11pt/1.3 'DC Display', sans-serif; color: #3A056A; margin: 6mm 0 2.5mm; }
table { width: 100%; border-collapse: collapse; }
th { background: #EDF1F7; color: #2F4368; font: 600 8pt/1.3 'DC Text', sans-serif; text-align: start; padding: 2mm 2.2mm; border-bottom: .75pt solid #C3CCDA; }
td { padding: 1.8mm 2.2mm; border-bottom: .5pt solid #DCE2EC; vertical-align: top; }
td.num, th.num { text-align: center; }
.mono { font-family: 'DC Mono', monospace; direction: ltr; unicode-bidi: embed; }
.ltr { direction: ltr; unicode-bidi: isolate; }
.mono { unicode-bidi: isolate; }
.chip { display: inline-block; padding: .4mm 2mm; font-size: 7.5pt; font-weight: 600; border: .75pt solid; }
.chip.ok { color: #0F7A5A; border-color: #0F7A5A; } .chip.warn { color: #B0731A; border-color: #B0731A; } .chip.crit { color: #C0342B; border-color: #C0342B; }
.box { display: inline-block; width: 4mm; height: 4mm; border: .75pt solid #414C61; }
.date-row td { background: #F6F8FB; font-weight: 600; color: #3A056A; }
.order { break-inside: avoid; margin-bottom: 4.5mm; border: .75pt solid #DCE2EC; }
.order .top { display: flex; justify-content: space-between; align-items: baseline; padding: 2.2mm 3mm; background: #F6F8FB; border-bottom: .75pt solid #DCE2EC; }
.order .top .name { font: 600 10pt/1.3 'DC Text', sans-serif; }
.order .top .meta { font-size: 8.5pt; color: #414C61; }
.order td.branch { font-weight: 600; color: #2F4368; }
.order .tot td { font-weight: 600; background: #FBFCFE; border-bottom: none; }
.note { margin-top: 5mm; padding: 3mm 4mm; border-inline-start: 1.5pt solid #3A056A; background: #F6F8FB; font-weight: 600; }
.cancel { padding: 2.5mm 3mm; color: #C0342B; font-weight: 600; }
.cust { break-before: page; }
.cust-head { display: flex; justify-content: space-between; align-items: baseline; border-bottom: 1.5pt solid #3A056A; padding-bottom: 2.5mm; margin-bottom: 4mm; }
.cust-name { font: 700 14pt/1.3 'DC Display', sans-serif; color: #3A056A; }
.cust-meta { font-size: 9pt; color: #414C61; }
"""


def build_pdf(items: list, lang: str, footer_note: str, totals: Optional[dict] = None,
              issued_at: Optional[datetime] = None) -> bytes:
    """
    items: عناصر الملخص (من order_approval.digest_items مع state)، مرتبة حسب التسليم ثم العميل.
    totals: {batch_id: {"pieces":..., "weight_kg":...}} اختياري.
    """
    from weasyprint import HTML
    lang = "ar" if lang == "ar" else "en"
    rtl = lang == "ar"
    totals = totals or {}
    issued_at = issued_at or datetime.now()
    customers = {i["company_name"] for i in items}
    weight = sum(float((totals.get(i["batch_id"]) or {}).get("weight_kg") or 0) for i in items if i["state"] != "cancelled")

    def state_label(s: str) -> str:
        return i18n.t("dg_" + s, lang)

    def name_of(i: dict) -> str:
        name = i["company_name"] + (f" ({i['brand_name']})" if i.get("brand_name") else "")
        return name + (" — Cash Sales" if lang == "en" else " — بيع نقدي") if i.get("order_type") == "cash" else name

    # الجدول المختصر مجمّعاً حسب تاريخ التسليم
    rows, last_date = [], None
    for n, i in enumerate(items, 1):
        d: date = i["delivery_date"]
        if d != last_date and len({x["delivery_date"] for x in items}) > 1:
            rows.append(f'<tr class="date-row"><td colspan="7">{_esc(_t("delivery", lang))}: {_esc(i18n.fmt_date(d, lang))}</td></tr>')
            last_date = d
        branches = len({l["branch"] for l in (i["lines"] or [])})
        rows.append(
            f'<tr><td class="num mono">{n}</td><td><span class="ltr">{_esc(name_of(i))}</span></td><td><span class="mono">{_esc(i["order_no"])}</span></td>'
            f'<td>{_esc(i18n.fmt_date(d, lang))}</td><td class="num mono">{branches or "—"}</td>'
            f'<td><span class="chip {STATE_CLASS[i["state"]]}">{_esc(state_label(i["state"]))}</span></td>'
            f'<td class="num"><span class="box"></span></td></tr>')

    # تفاصيل الطلبات: صفحة مستقلة لكل عميل (طلباته بكل تواريخ التسليم في صفحته)، والفرع يظهر مرة واحدة أعلى أصنافه
    numbering = {id(i): n for n, i in enumerate(items, 1)}
    by_customer = {}
    for i in items:
        by_customer.setdefault(name_of(i), []).append(i)
    pages = []
    for cust, cust_items in sorted(by_customer.items(), key=lambda kv: kv[0].lower()):
        cust_weight = sum(float((totals.get(i["batch_id"]) or {}).get("weight_kg") or 0) for i in cust_items if i["state"] != "cancelled")
        details = []
        for i in cust_items:
            n = numbering[id(i)]
            top = (f'<div class="top"><div class="name">{n}. {_esc(name_of(i))}</div>'
                   f'<div class="meta"><span class="mono">{_esc(i["order_no"])}</span> · {_esc(i18n.fmt_date(i["delivery_date"], lang))} · '
                   f'<span class="chip {STATE_CLASS[i["state"]]}">{_esc(state_label(i["state"]))}</span></div></div>')
            if not i["lines"]:
                details.append(f'<div class="order">{top}<div class="cancel">{_esc(_t("cancelled_note", lang))}</div></div>')
                continue
            body, prev = [], None
            for l in sorted(i["lines"], key=lambda x: (x["branch"], x["product"])):
                branch_cell = _esc(l["branch"]) if l["branch"] != prev else ""
                prev = l["branch"]
                # الأسماء الإنجليزية داخل span باتجاه ltr حتى تبقى محاذاة الخلية مع اتجاه الصفحة
                body.append(f'<tr><td class="branch"><span class="ltr">{branch_cell}</span></td><td><span class="ltr">{_esc(l["product"])}</span></td>'
                            f'<td class="num mono">{_qty(l["quantity"])}</td><td><span class="ltr">{_esc(l["unit"])}</span></td></tr>')
            t = totals.get(i["batch_id"]) or {}
            extra = ""
            if t.get("pieces"):
                extra = f'≈ {int(t["pieces"]):,} {i18n.t("pcs", lang)}' + (f' · {float(t["weight_kg"]):,.1f} {i18n.t("kg", lang)}' if t.get("weight_kg") else "")
            if extra:
                body.append(f'<tr class="tot"><td colspan="2">{_esc(_t("total", lang))}</td><td colspan="2"><span class="mono">{_esc(extra)}</span></td></tr>')
            details.append(
                f'<div class="order">{top}<table><tr><th>{_t("branch", lang)}</th><th>{_t("product", lang)}</th>'
                f'<th class="num">{_t("qty", lang)}</th><th>{_t("unit", lang)}</th></tr>{"".join(body)}</table></div>')

        count = len(cust_items)
        count_txt = ((f"{count} order" if count == 1 else f"{count} orders") if lang == "en"
                     else ("طلب واحد" if count == 1 else f"{count} طلبات"))
        meta = count_txt + (f' · {cust_weight:,.0f} {i18n.t("kg", lang)}' if cust_weight else "")
        pages.append(f'<section class="cust"><div class="cust-head"><div class="cust-name">{_esc(cust)}</div>'
                     f'<div class="cust-meta">{_esc(meta)}</div></div>{"".join(details)}</section>')

    logo = f'<img src="file://{LOGO_PATH}">' if os.path.exists(LOGO_PATH) else ""
    kpis = (f'<div class="kpi"><div class="v">{len(items)}</div><div class="l">{_t("orders", lang)}</div></div>'
            f'<div class="kpi"><div class="v">{len(customers)}</div><div class="l">{_t("customers", lang)}</div></div>'
            + (f'<div class="kpi"><div class="v">{weight:,.0f} {i18n.t("kg", lang)}</div><div class="l">{_t("weight", lang)}</div></div>' if weight else ""))
    html = f"""<!DOCTYPE html><html lang="{lang}" dir="{'rtl' if rtl else 'ltr'}"><head><meta charset="utf-8">
<style>{_font_faces()}{CSS.replace("__INTERNAL__", _t("internal", lang))}</style></head><body>
<div class="head"><div><h1>{_t("title", lang)}</h1>
<div class="issued">{_t("issued", lang)}: <span class="mono">{issued_at.strftime("%d/%m/%Y %H:%M")}</span></div></div>{logo}</div>
<div class="kpis">{kpis}</div>
<h2>{_t("summary", lang)}</h2>
<table><tr><th class="num">#</th><th>{_t("customer", lang)}</th><th>{_t("order_no", lang)}</th><th>{_t("delivery", lang)}</th>
<th class="num">{_t("branches", lang)}</th><th>{_t("status", lang)}</th><th class="num">{_t("planned", lang)}</th></tr>{"".join(rows)}</table>
<div class="note">{_esc(footer_note.replace("*", ""))}</div>
{"".join(pages)}
</body></html>"""
    return HTML(string=html, base_url=BASE_DIR).write_pdf()
