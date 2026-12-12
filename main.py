"""
main.py - Enterprise AI Sales CRM & Industrial Bakery Intelligence
Food Development Company (شركة تنمية الغذاء)
Features:
- Dynamic Semantic AI Order & Branch Matching (No hardcoded dictionaries)
- Intelligent Branch Auto-Provisioning & Interactive Location Prompting
- Universal Historical Orders Reconciliation & Backfill Endpoint (/api/analytics/reconcile-missed-orders)
- SQL Parameter Safeguards against string format crashes
- Direct Session Reset Endpoint (/api/whatsapp/disconnect) with Database Purge
- Sales Staff Whitelisting & Auto-Exclusion from Customer Bot Triggers
- Real-time Message Edit & Message Revocation (Deletion) Tracking for Logistics
- Two-Tier Intent Verification Pipeline (NEW_ORDER vs DISCUSSION)
- ASAP Flexible Delivery Scheduling (Subject to Logistics Schedule)
"""

import os
import io
import sys
import json
import uuid
import base64
import logging
import subprocess
import csv
import re
import math
import asyncio
import random
from datetime import datetime, timedelta, date
from typing import Optional, List, Dict
from contextlib import asynccontextmanager
from fastapi import FastAPI, HTTPException, Response, Request, UploadFile, File, Form
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, StreamingResponse, FileResponse, JSONResponse
from pydantic import BaseModel
import security
import db_pool
import ai_client
import order_engine
import order_approval
import visitor_chat
import mailer
import i18n
import knowledge
import direct_chat
import catalog
import branch_import
import reports
import psycopg2
from psycopg2.extras import RealDictCursor
import pyotp
import qrcode
import httpx
import time

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
# طلبات httpx الداخلية (فحص الواتساب كل دقيقة) كانت تملأ السجلات وتُخفي الأحداث المهمة
logging.getLogger("httpx").setLevel(logging.WARNING)
logger = logging.getLogger("SalesCRM")

DATABASE_URL = os.getenv("DATABASE_URL") or os.getenv("DATABASE_PUBLIC_URL") or os.getenv("POSTGRES_URL") or ""
PERPLEXITY_API_KEY = os.getenv("PERPLEXITY_API_KEY", "").strip()

UPLOADS_FOLDER = os.path.join(os.path.dirname(__file__), "uploads")
os.makedirs(UPLOADS_FOLDER, exist_ok=True)
CATALOG_FILE_PATH = os.path.join(UPLOADS_FOLDER, "fdc_catalog.pdf")

whatsapp_process = None

dispatched_messages_cache: Dict[str, dict] = {}

def get_db_connection():
    """اتصال من المجمّع (Connection Pool) - close() يعيده للمجمّع بدل إغلاقه"""
    return db_pool.get_pooled_connection(DATABASE_URL)

def run_isolated_ddl(sql_statement: str):
    conn = get_db_connection()
    if not conn:
        return
    try:
        conn.autocommit = True
        with conn.cursor() as cur:
            cur.execute(sql_statement)
    except Exception as e:
        logger.warning(f"DDL notice ({sql_statement[:35]}...): {e}")
    finally:
        conn.close()

MAX_CATALOG_BYTES = 15 * 1024 * 1024


def exhibition_file_info() -> Optional[dict]:
    """الملف المرفق مع رسالة الترحيب (كتالوج PDF أو صورة): يُستعاد من القاعدة إن مُسح القرص"""
    restore_catalog_from_db()
    if not os.path.exists(CATALOG_FILE_PATH):
        return None
    conn = get_db_connection()
    name, mime = "FDC_Catalogue.pdf", "application/pdf"
    if conn:
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT file_name, mime_type FROM stored_files WHERE file_key = 'catalog_pdf';")
                row = cur.fetchone()
                if row:
                    name, mime = row["file_name"] or name, row["mime_type"] or mime
        except Exception:
            pass
        finally:
            conn.close()
    return {"path": CATALOG_FILE_PATH, "name": name, "mime": mime}


def restore_catalog_from_db():
    """
    قرص حاوية Railway مؤقت ويُمسح مع كل نشر، لذلك الكتالوج محفوظ في قاعدة البيانات
    ويُستعاد إلى القرص عند تشغيل الخادم.
    """
    if os.path.exists(CATALOG_FILE_PATH):
        return
    conn = get_db_connection()
    if not conn:
        return
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT content FROM stored_files WHERE file_key = 'catalog_pdf';")
            row = cur.fetchone()
        if row and row["content"]:
            with open(CATALOG_FILE_PATH, "wb") as f:
                f.write(bytes(row["content"]))
            logger.info("Catalog PDF restored from database.")
    except Exception as e:
        logger.warning(f"Catalog restore skipped: {e}")
    finally:
        conn.close()


async def send_whatsapp_direct(target_phone_or_group: str, message: str) -> bool:
    if not target_phone_or_group:
        return False
    try:
        async with httpx.AsyncClient() as client:
            resp = await client.post(
                "http://127.0.0.1:3001/send-message",
                json={"phone_or_group": target_phone_or_group, "message": message},
                timeout=5.0
            )
            return resp.status_code == 200
    except Exception:
        return False

async def send_whatsapp_document(target_phone_or_group: str, caption: str, file_bytes: bytes, filename: str) -> bool:
    try:
        b64_data = base64.b64encode(file_bytes).decode("utf-8")
        async with httpx.AsyncClient() as client:
            resp = await client.post(
                "http://127.0.0.1:3001/send-document",
                json={
                    "phone_or_group": target_phone_or_group,
                    "caption": caption,
                    "file_base64": b64_data,
                    "file_name": filename
                },
                timeout=25.0
            )
            return resp.status_code == 200
    except Exception as e:
        logger.error(f"Error sending WhatsApp document: {e}")
        return False

def calculate_distance_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    R = 6371.0
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    a = math.sin(dlat / 2)**2 + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) * math.sin(dlon / 2)**2
    c = 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))
    return R * c

def normalize_unit_name(raw_unit: str) -> str:
    if not raw_unit:
        return "Carton"
    u = raw_unit.strip().lower()
    if any(k in u for k in ['كرتون', 'كراتين', 'كرتونين', 'carton', 'cartons', 'box', 'boxes', 'ctn']):
        return "Carton"
    elif any(k in u for k in ['حبة', 'حبات', 'قطعة', 'pc', 'pcs', 'piece']):
        return "Piece"
    elif any(k in u for k in ['كيس', 'أكياس', 'bag', 'bags', 'pack', 'packs']):
        return "Pack"
    return "Carton"

async def get_location_address(location_url: str) -> dict:
    if not location_url:
        return {}
    coord_match = re.search(r'q=([0-9\.\-]+),([0-9\.\-]+)', location_url)
    if not coord_match:
        return {}
    lat, lon = coord_match.group(1), coord_match.group(2)
    try:
        url = f"https://nominatim.openstreetmap.org/reverse?format=json&lat={lat}&lon={lon}&zoom=18&addressdetails=1"
        headers = {"User-Agent": "FDCBakeryLogistics/2.8"}
        async with httpx.AsyncClient() as client:
            resp = await client.get(url, headers=headers, timeout=3.5)
            if resp.status_code == 200:
                data = resp.json().get("address", {})
                return {
                    "road": data.get("road") or data.get("street") or "",
                    "suburb": data.get("suburb") or data.get("neighbourhood") or data.get("residential") or data.get("city_district") or "",
                    "city": data.get("city") or data.get("town") or data.get("county") or "Muscat"
                }
    except Exception as e:
        logger.warning(f"Error reverse geocoding: {e}")
    return {}

def auto_create_new_branch(customer_id: int, branch_name: str, branch_phone: str, location_url: str, city: str = "مسقط") -> dict:
    conn = get_db_connection()
    if not conn:
        return None
    try:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT * FROM customer_branches 
                WHERE customer_id = %s AND location_url = %s
                LIMIT 1;
            """, (customer_id, location_url))
            existing = cur.fetchone()
            if existing:
                return existing

            cur.execute("""
                INSERT INTO customer_branches (customer_id, branch_name, branch_phone, location_url, city)
                VALUES (%s, %s, %s, %s, %s)
                RETURNING *;
            """, (customer_id, branch_name.strip(), branch_phone.strip(), location_url.strip(), city))
            new_b = cur.fetchone()
            conn.commit()
            logger.info(f"Auto-provisioned new branch: {branch_name} for customer ID {customer_id}")
            return new_b
    except Exception as e:
        logger.error(f"Error auto-creating branch: {e}")
        return None
    finally:
        conn.close()

def get_customer_habitual_items(customer_id: int) -> list:
    conn = get_db_connection()
    if not conn:
        return []
    try:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT item_name, COUNT(*) as frequency 
                FROM dispatched_orders 
                WHERE customer_id = %s AND item_name NOT LIKE %s
                GROUP BY item_name 
                ORDER BY frequency DESC 
                LIMIT 3;
            """, (customer_id, "%في مجال%"))
            rows = cur.fetchall()
            return [r["item_name"] for r in rows if r["item_name"]]
    except Exception as e:
        logger.warning(f"Error getting habitual items: {e}")
        return []
    finally:
        conn.close()

async def extract_order_and_branch_with_ai(text: str, customer_brand: str, registered_branches: list, habitual_items: list) -> dict:
    """
    تحليل ذكي ديناميكي موحد:
    - يطابق الفرع دلالياً مع الفروع المسجلة (حتى لو كتب بالعربي أو بالعامية مثل 'بوشر' -> 'Bawshar Branch').
    - يكتشف أي فرع جديد غير مسجل ويترجمه فوراً للإنجليزية (مثل 'Amerat Branch').
    - يستخرج الأصناف والكميات ويترجمها للإنجليزية، ويفترض الصنف المعتاد في حال إغفال اسم الخبز (مثل '10 كراتين بوشر').
    """
    branches_context = [b.get("branch_name") for b in registered_branches] if registered_branches else []
    history_hint = ", ".join(habitual_items) if habitual_items else "Brioche Bun, Potato Bun"

    if PERPLEXITY_API_KEY:
        prompt = (
            f"You are an industrial bakery logistics dispatcher.\n"
            f"Customer '{customer_brand}' sent this order message in Arabic or English:\n"
            f"\"\"\"{text}\"\"\"\n\n"
            f"Client's registered delivery branches in our CRM database: {branches_context}\n"
            f"Client's recurring/habitual products from past orders: [{history_hint}]\n\n"
            f"Tasks:\n"
            f"1. Extract items & quantities formatted strictly in English lines like '- Potato Burger Bun: 10 Cartons'. If bread type is missing (e.g. '10 كراتين'), assume the habitual product.\n"
            f"2. Identify the target delivery branch:\n"
            f"   - Match it to one of the registered branches if mentioned (e.g., 'بوشر' matches 'Bawshar Branch', 'الخوض' matches 'Al Khoudh Branch').\n"
            f"   - If an unlisted/new branch area is specified (e.g., 'العامرات' or 'سلطنة' or 'صلالة'), provide its English name (e.g., 'Al Amerat Branch') and set 'matched_existing' to false and 'is_new_branch' to true.\n"
            f"   - If no branch is mentioned at all, set 'branch_name' to null.\n\n"
            f"Return STRICT JSON only without Markdown or backticks:\n"
            f"{{\n"
            f"  \"items\": [\"Potato Burger Bun: 10 Cartons\"],\n"
            f"  \"branch_name\": \"Bawshar Branch\",\n"
            f"  \"matched_existing\": true,\n"
            f"  \"is_new_branch\": false\n"
            f"}}"
        )
        try:
            url = "https://api.perplexity.ai/chat/completions"
            headers = {"Authorization": f"Bearer {PERPLEXITY_API_KEY}", "Content-Type": "application/json"}
            payload = {
                "model": "sonar",
                "messages": [{"role": "user", "content": prompt}],
                "temperature": 0.1,
                "max_tokens": 160
            }
            async with httpx.AsyncClient() as client:
                resp = await client.post(url, json=payload, headers=headers, timeout=5.5)
                if resp.status_code == 200:
                    raw = resp.json()["choices"][0]["message"]["content"].strip()
                    json_match = re.search(r'\{.*\}', raw, re.DOTALL)
                    if json_match:
                        return json.loads(json_match.group(0))
        except Exception as e:
            logger.warning(f"AI semantic branch & order extraction fallback: {e}")

    # Fallback في حال تعذر الذكاء الاصطناعي
    qty_match = re.search(r'(\d+)', text)
    qty = qty_match.group(1) if qty_match else "10"
    default_product = habitual_items[0] if habitual_items else "Burger Buns (Standard)"
    fallback_branch = registered_branches[0].get("branch_name") if registered_branches else None
    return {
        "items": [f"{default_product}: {qty} Cartons"],
        "branch_name": fallback_branch,
        "matched_existing": bool(fallback_branch),
        "is_new_branch": False
    }

async def classify_order_intent(text: str) -> bool:
    clean = text.strip().lower()

    inquiry_indicators = [
        "متى", "وين", "وصل", "تأخر", "فاتورة", "حساب", "غيرو", "ليش", "كنسل", 
        "عدل", "بدون فاتورة", "خليهم", "معاكم", "بكم", "السعر", "سلام", "شكرا", "thank"
    ]
    if any(q in clean for q in inquiry_indicators):
        if not (("branch" in clean or "فرع" in clean) and re.search(r'\d+\s*(box|boxes|carton|ctn|كرتون|كراتين)', clean)):
            return False

    if PERPLEXITY_API_KEY:
        prompt = (
            "أنت مصنف ذكي متخصص في فرز رسائل مجموعات مبيعات المخابز الصناعية.\n"
            "حلل الرسالة التالية بدقة وحدد هل هي (طلب توريد جديد محدد) أم (نقاش، استفسار، متابعة موعد، تعديل على كمية، سؤال عن فاتورة، أو حديث عام).\n\n"
            f"نص الرسالة: \"\"\"{text}\"\"\"\n\n"
            "شروط التصنيف الصارمة:\n"
            "1. أجب بكلمة واحدة فقط: NEW_ORDER إذا كانت الرسالة تتضمن أمر شراء جديداً ومحدداً بالأصناف والكميات المطلوبة للتسليم.\n"
            "2. أجب بكلمة واحدة فقط: DISCUSSION إذا كانت الرسالة سؤالاً، استفساراً، متابعة وصول، تعديلاً شفهياً لطلب سابق، أو رداً عادياً.\n"
            "جوابك (كلمة واحدة فقط):"
        )
        try:
            url = "https://api.perplexity.ai/chat/completions"
            headers = {"Authorization": f"Bearer {PERPLEXITY_API_KEY}", "Content-Type": "application/json"}
            payload = {
                "model": "sonar",
                "messages": [{"role": "user", "content": prompt}],
                "temperature": 0.0,
                "max_tokens": 10
            }
            async with httpx.AsyncClient() as client:
                resp = await client.post(url, json=payload, headers=headers, timeout=4.5)
                if resp.status_code == 200:
                    verdict = resp.json()["choices"][0]["message"]["content"].strip().upper()
                    return "NEW_ORDER" in verdict
        except Exception as e:
            logger.warning(f"Intent classifier call failed, falling back to rule engine: {e}")

    has_quantity = bool(re.search(r'\d+\s*(box|boxes|cartoon|carton|cartons|ctn|كرتون|كراتين|حبة|حبات|كيس|درزن)', clean))
    is_not_question = not any(q in clean for q in ["متى", "وين", "وصل", "تأخر", "؟", "?"])
    return has_quantity and is_not_question

def save_dispatched_order_items(customer_id: int, customer_name: str, branch_name: str, order_date_str: str, cleaned_items: list, message_id: Optional[str] = None):
    conn = get_db_connection()
    if not conn:
        return
    try:
        try:
            parsed_date = datetime.strptime(order_date_str.strip(), "%d/%m/%Y").date()
        except Exception:
            parsed_date = datetime.now().date()

        with conn.cursor() as cur:
            # عند تعديل العميل لرسالة الطلب (أو إعادة إرسال الـ webhook) تُستبدل أصناف الطلبية السابقة بالكامل
            # حتى تعكس الإحصائيات النسخة الأخيرة من الطلب فقط
            if message_id:
                cur.execute("DELETE FROM dispatched_orders WHERE message_id = %s;", (message_id,))

            for item in cleaned_items:
                if not item or item == "Items specified in customer communication":
                    continue

                item_name = ""
                qty = 1
                unit = "Carton"

                if ":" in item:
                    parts = item.split(":", 1)
                    item_name = parts[0].strip().lstrip("-").strip()
                    qty_part = parts[1].strip()
                    
                    q_match = re.search(r'(\d+)', qty_part)
                    qty = int(q_match.group(1)) if q_match else 1
                    
                    unit_match = re.search(r'[A-Za-z\u0600-\u06FF]+', qty_part)
                    unit = normalize_unit_name(unit_match.group(0) if unit_match else "Carton")
                else:
                    q_match = re.search(r'(\d+)', item)
                    qty = int(q_match.group(1)) if q_match else 1
                    
                    clean_item = re.sub(r'[:=\-\d]+', ' ', item)
                    clean_item = re.sub(r'\b(box|boxes|carton|cartons|ctn|كرتون|كراتين|في مجال|طلب|اليوم|محتاجين)\b', ' ', clean_item, flags=re.IGNORECASE)
                    item_name = ' '.join(clean_item.split()).strip()
                    unit = "Carton"

                if not item_name or any(noise in item_name.lower() for noise in ['في مجال', 'طلب اليوم', 'طلب']):
                    item_name = "Burger Buns (Standard)"

                cur.execute("""
                INSERT INTO dispatched_orders (customer_id, customer_name, branch_name, order_date, item_name, quantity, unit, message_id)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (message_id, item_name) WHERE message_id IS NOT NULL
                DO UPDATE SET quantity = dispatched_orders.quantity + EXCLUDED.quantity;
                """, (customer_id, customer_name, branch_name, parsed_date, item_name[:200], qty, unit, message_id))
            conn.commit()
    except Exception as e:
        conn.rollback()
        logger.error(f"Error saving dispatched order items: {e}")
    finally:
        conn.close()

async def format_dispatch_order_en(
    text: str, 
    customer: dict, 
    sender_phone: str, 
    sender_name: str, 
    branches: list,
    shared_location: str = ""
) -> tuple:
    loc_match = re.search(r'(https?://[^\s]+)', text)
    location_url = shared_location if shared_location else (loc_match.group(1) if loc_match else "")

    contact_match = re.search(r'(?:contact|phone|tel|رقم|mobile)[:\s]*([0-9\+\s]{7,15})', text, re.IGNORECASE)
    branch_contact = contact_match.group(1).strip().replace(" ", "") if contact_match else ""

    delivery_date = "ASAP (Subject to Logistics Schedule)"
    coming_match = re.search(r'(?:coming|delivery|توصيل|وصول)[:\s]*([0-9]{1,2}[\.\/\-][0-9]{1,2}[\.\/\-][0-9]{2,4})', text, re.IGNORECASE)
    if coming_match:
        delivery_date = f"{coming_match.group(1).strip()} (Requested Date)"

    date_match = re.search(r'(?:date|تاريخ)[:\s]*([0-9]{1,2}[\.\/\-][0-9]{1,2}[\.\/\-][0-9]{2,4})', text, re.IGNORECASE)
    order_date = date_match.group(1).strip() if date_match else datetime.now().strftime("%d/%m/%Y")

    brand_name = customer.get("brand_name") or ""
    habitual_items = get_customer_habitual_items(customer.get("id", 0))

    # استخراج دلالي ذكي للأصناف والفرع
    ai_result = await extract_order_and_branch_with_ai(text, brand_name, branches, habitual_items)
    cleaned_items = ai_result.get("items", [])
    extracted_branch_name = ai_result.get("branch_name")
    is_new_branch = bool(ai_result.get("is_new_branch"))

    matched_branch = None

    # مطابقة الفرع المكتشف مع قاعدة البيانات
    if extracted_branch_name and branches:
        for b in branches:
            if b.get("branch_name", "").lower() in extracted_branch_name.lower() or extracted_branch_name.lower() in b.get("branch_name", "").lower():
                matched_branch = b
                extracted_branch_name = b.get("branch_name")
                is_new_branch = False
                break

    # معالجة اللوكيشن الجغرافي عند إرفاقه
    if location_url:
        coord_match = re.search(r'q=([0-9\.\-]+),([0-9\.\-]+)', location_url)
        curr_lat = float(coord_match.group(1)) if coord_match else None
        curr_lon = float(coord_match.group(2)) if coord_match else None

        extracted_addr = await get_location_address(location_url)
        road = extracted_addr.get("road", "")
        suburb = extracted_addr.get("suburb", "")
        city = extracted_addr.get("city", "Muscat")

        if curr_lat and curr_lon and branches:
            for b in branches:
                b_url = b.get("location_url", "")
                b_coords = re.search(r'q=([0-9\.\-]+),([0-9\.\-]+)', b_url)
                if b_coords:
                    dist = calculate_distance_km(curr_lat, curr_lon, float(b_coords.group(1)), float(b_coords.group(2)))
                    if dist <= 0.35:
                        matched_branch = b
                        is_new_branch = False
                        break

        # إذا كان الموقع بعيداً عن الفروع المسجلة، يتم تسجيله ذاتياً كفرع جديد
        if not matched_branch:
            is_new_branch = True
            auto_b_name = extracted_branch_name or (f"{suburb} Branch ({road})" if (suburb and road) else (f"{suburb} Branch" if suburb else "New Delivery Branch"))
            created_b = auto_create_new_branch(
                customer_id=customer["id"],
                branch_name=auto_b_name,
                branch_phone=sender_phone,
                location_url=location_url,
                city=city
            )
            matched_branch = created_b or {"branch_name": auto_b_name, "branch_phone": sender_phone}
            extracted_branch_name = auto_b_name

    # هل تم التعرف على الفرع بشكل قاطع؟
    branch_identified = False
    if matched_branch:
        branch_identified = True
        branch_name = matched_branch.get("branch_name", "Main Branch")
        if not location_url and matched_branch.get("location_url"):
            location_url = matched_branch["location_url"]
        if not branch_contact and matched_branch.get("branch_phone"):
            branch_contact = matched_branch["branch_phone"]
    elif extracted_branch_name and not is_new_branch:
        branch_identified = True
        branch_name = extracted_branch_name
    elif not extracted_branch_name and branches and len(branches) == 1:
        # إذا كان للعميل فرع واحد فقط مسجل ولم يذكر شيئاً
        branch_identified = True
        matched_branch = branches[0]
        branch_name = matched_branch.get("branch_name", "Main Branch")
        if not location_url and matched_branch.get("location_url"):
            location_url = matched_branch["location_url"]
        if not branch_contact and matched_branch.get("branch_phone"):
            branch_contact = matched_branch["branch_phone"]
    else:
        # فرع غير محدد أو جديد تماماً بدون لوكيشن
        branch_identified = False
        branch_name = extracted_branch_name or "Unspecified Branch"

    if not branch_contact:
        branch_contact = sender_phone if sender_phone else (customer.get("phone") or "N/A")

    items_formatted = "\n".join([f"- {it.lstrip('-').strip()}" for it in cleaned_items])

    header_title = "*DISPATCH & DELIVERY ORDER (NEW BRANCH ALERT 🚨)*" if is_new_branch else "*DISPATCH & DELIVERY ORDER*"
    branch_display = f"{branch_name} ⭐️ [NEW BRANCH - FIRST DELIVERY]" if is_new_branch else branch_name
    
    new_branch_notice = ""
    if is_new_branch:
        new_branch_notice = (
            f"----------------------------------------\n"
            f"⚠️ *Logistics Note:* This is a newly established branch location. Please verify location pin and contact receiver on arrival.\n"
        )

    formatted_msg = (
        f"{header_title}\n"
        f"----------------------------------------\n"
        f"*Company:* {customer.get('company_name', 'Customer')}\n"
        f"*Brand:* {brand_name if brand_name else customer.get('company_name', '')}\n"
        f"*Branch:* {branch_display}\n"
        f"*Order Received Date:* {order_date}\n"
        f"*Target Delivery Date:* {delivery_date}\n"
        f"----------------------------------------\n"
        f"*Ordered Items & Quantities:*\n"
        f"{items_formatted}\n"
        f"----------------------------------------\n"
        f"*Branch Contact:* {branch_contact}\n"
        f"*Delivery Location:*\n"
        f"{location_url if location_url else 'Registered Branch Location'}\n"
        f"{new_branch_notice}"
        f"----------------------------------------\n"
        f"Food Development Co. | Logistics & Operations"
    )

    return formatted_msg, branch_name, order_date, cleaned_items, branch_identified

def init_database():
    conn = get_db_connection()
    if not conn:
        return

    try:
        with conn.cursor() as cur:
            cur.execute("""
            CREATE TABLE IF NOT EXISTS whatsapp_session_snapshots (
                session_name VARCHAR(50) PRIMARY KEY,
                snapshot_data JSONB NOT NULL,
                updated_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
            );
            """)

            cur.execute("""
            CREATE TABLE IF NOT EXISTS system_auth (
                id SERIAL PRIMARY KEY,
                username VARCHAR(100) UNIQUE NOT NULL,
                totp_secret VARCHAR(64) NOT NULL,
                is_2fa_enabled BOOLEAN DEFAULT FALSE
            );
            """)
            cur.execute("SELECT COUNT(*) FROM system_auth WHERE username = 'admin';")
            if cur.fetchone()["count"] == 0:
                default_secret = pyotp.random_base32()
                cur.execute(
                    "INSERT INTO system_auth (username, totp_secret, is_2fa_enabled) VALUES (%s, %s, %s);",
                    ('admin', default_secret, False)
                )

            cur.execute("""
            CREATE TABLE IF NOT EXISTS system_config (
                key_name VARCHAR(100) PRIMARY KEY,
                key_value TEXT NOT NULL
            );
            """)

            cur.execute("""
            CREATE TABLE IF NOT EXISTS products_catalog (
                id SERIAL PRIMARY KEY,
                sku VARCHAR(100) UNIQUE,
                name_ar VARCHAR(250) NOT NULL,
                name_en VARCHAR(250) DEFAULT '',
                weight_spec VARCHAR(100) DEFAULT '',
                primary_packaging VARCHAR(150) DEFAULT '',
                carton_pack_spec VARCHAR(200) DEFAULT '',
                notes TEXT DEFAULT '',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
            """)

            cur.execute("""
            CREATE TABLE IF NOT EXISTS sales_executives (
                id SERIAL PRIMARY KEY,
                name VARCHAR(150) NOT NULL,
                employee_code VARCHAR(50) UNIQUE NOT NULL,
                phone_number VARCHAR(30) UNIQUE NOT NULL,
                region VARCHAR(100) NOT NULL,
                monthly_target NUMERIC(12, 2) DEFAULT 0.00,
                achieved_sales NUMERIC(12, 2) DEFAULT 0.00,
                total_expenses NUMERIC(12, 2) DEFAULT 0.00,
                status VARCHAR(20) DEFAULT 'نشط'
            );
            """)

            cur.execute("""
            CREATE TABLE IF NOT EXISTS customer_accounts (
                id SERIAL PRIMARY KEY,
                company_name VARCHAR(200) NOT NULL,
                brand_name VARCHAR(200) DEFAULT '',
                sector VARCHAR(100) NOT NULL,
                region VARCHAR(100) DEFAULT 'مسقط',
                contact_person VARCHAR(150) NOT NULL,
                phone VARCHAR(30) NOT NULL,
                assigned_rep_id INT REFERENCES sales_executives(id) ON DELETE SET NULL,
                assigned_rep_name VARCHAR(150) DEFAULT '',
                notes TEXT DEFAULT '',
                whatsapp_group_id VARCHAR(100),
                tier VARCHAR(10) DEFAULT 'B',
                status VARCHAR(20) DEFAULT 'نشط'
            );
            """)

            cur.execute("""
            CREATE TABLE IF NOT EXISTS customer_branches (
                id SERIAL PRIMARY KEY,
                customer_id INT REFERENCES customer_accounts(id) ON DELETE CASCADE,
                branch_name VARCHAR(150) NOT NULL,
                branch_phone VARCHAR(50) DEFAULT '',
                location_url TEXT DEFAULT '',
                city VARCHAR(100) DEFAULT 'مسقط',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
            """)

            cur.execute("""
            CREATE TABLE IF NOT EXISTS dispatched_orders (
                id SERIAL PRIMARY KEY,
                customer_id INT REFERENCES customer_accounts(id) ON DELETE CASCADE,
                customer_name VARCHAR(200) NOT NULL,
                branch_name VARCHAR(150) NOT NULL,
                order_date DATE NOT NULL DEFAULT CURRENT_DATE,
                item_name VARCHAR(200) NOT NULL,
                quantity INT NOT NULL DEFAULT 1,
                unit VARCHAR(50) DEFAULT 'Carton',
                message_id VARCHAR(100),
                created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
            );
            """)

            cur.execute("""
            UPDATE dispatched_orders 
            SET item_name = 'Burger Buns (Standard)' 
            WHERE item_name ILIKE '%في مجال%' OR item_name ILIKE '%طلب اليوم%';

            UPDATE dispatched_orders 
            SET unit = 'Carton' 
            WHERE unit IN ('كراتين', 'كرتون', 'box', 'boxes', 'ctn');
            """)

            cur.execute("""
            CREATE TABLE IF NOT EXISTS sales_targets (
                id SERIAL PRIMARY KEY,
                title VARCHAR(250) NOT NULL,
                customer_id INT,
                customer_name VARCHAR(200) NOT NULL,
                rep_id INT,
                rep_name VARCHAR(150) NOT NULL,
                target_value NUMERIC(12, 2) DEFAULT 0.00,
                pipeline_stage VARCHAR(50) DEFAULT 'LEAD_CONTACT',
                status VARCHAR(30) DEFAULT 'IN_PROGRESS'
            );
            """)

            cur.execute("""
            CREATE TABLE IF NOT EXISTS sample_deliveries (
                id SERIAL PRIMARY KEY,
                customer_name VARCHAR(200),
                rep_name VARCHAR(150),
                product_name VARCHAR(200),
                qty_free INT NOT NULL DEFAULT 1,
                delivery_date DATE DEFAULT CURRENT_DATE,
                status VARCHAR(50) DEFAULT 'قيد التجربة',
                feedback_notes TEXT DEFAULT '',
                converted_po_id VARCHAR(100) DEFAULT '—',
                po_value NUMERIC(12, 2) DEFAULT 0.00
            );
            """)

            cur.execute("""
            CREATE TABLE IF NOT EXISTS calendar_events (
                id SERIAL PRIMARY KEY,
                customer_name VARCHAR(200),
                rep_name VARCHAR(255),
                task_type VARCHAR(150),
                scheduled_at VARCHAR(50),
                location VARCHAR(255),
                change_notes TEXT DEFAULT '',
                route_code VARCHAR(50) DEFAULT 'R-01',
                execution_status VARCHAR(50) DEFAULT 'PENDING'
            );
            """)

            cur.execute("""
            CREATE TABLE IF NOT EXISTS expenses_log (
                id SERIAL PRIMARY KEY,
                rep_id INT,
                rep_name VARCHAR(150) NOT NULL,
                expense_type VARCHAR(100) NOT NULL,
                amount NUMERIC(12, 2) NOT NULL,
                notes TEXT DEFAULT '',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
            """)

            cur.execute("""
            CREATE TABLE IF NOT EXISTS whatsapp_logs (
                id SERIAL PRIMARY KEY,
                created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
                sender_name VARCHAR(150) NOT NULL,
                sender_phone VARCHAR(50) DEFAULT '',
                channel_name VARCHAR(150) DEFAULT 'محادثة مباشرة',
                is_external_call BOOLEAN DEFAULT FALSE,
                message_body TEXT NOT NULL
            );
            """)

            cur.execute("""
            CREATE TABLE IF NOT EXISTS ai_agents (
                id SERIAL PRIMARY KEY,
                name VARCHAR(150) NOT NULL,
                listen_scope VARCHAR(50) DEFAULT 'ALL_GROUPS',
                dispatch_channel VARCHAR(100) DEFAULT '',
                system_prompt TEXT NOT NULL,
                is_active BOOLEAN DEFAULT TRUE
            );
            """)
        conn.commit()
    except Exception as e:
        logger.error(f"Error initializing DB: {e}")
        conn.rollback()
    finally:
        conn.close()

    run_isolated_ddl("ALTER TABLE whatsapp_logs ADD COLUMN IF NOT EXISTS sender_phone VARCHAR(50) DEFAULT '';")
    run_isolated_ddl("ALTER TABLE dispatched_orders ADD COLUMN IF NOT EXISTS message_id VARCHAR(100);")
    # الأسماء البديلة للفرع (مثل صلالة / Salalah / SLL) يستخدمها البوت لمطابقة الفرع دون سؤال العميل
    run_isolated_ddl("ALTER TABLE customer_branches ADD COLUMN IF NOT EXISTS aliases TEXT DEFAULT '';")

    # الطلبية الواحدة (رسالة واتساب واحدة) قد تحتوي عدة أصناف، لذلك يكون التفرد على (رقم الرسالة + الصنف)
    # بدلاً من رقم الرسالة وحده الذي كان يُسقط كل الأصناف بعد الأول ويُفشل الإدخال بالكامل.
    run_isolated_ddl("DROP INDEX IF EXISTS idx_dispatched_orders_msg_id;")
    run_isolated_ddl("ALTER TABLE dispatched_orders DROP CONSTRAINT IF EXISTS dispatched_orders_message_id_key;")
    run_isolated_ddl("""
        DELETE FROM dispatched_orders a USING dispatched_orders b
        WHERE a.message_id IS NOT NULL AND a.message_id = b.message_id
          AND a.item_name = b.item_name AND a.id > b.id;
    """)
    run_isolated_ddl("""
        CREATE UNIQUE INDEX IF NOT EXISTS idx_dispatched_orders_msg_item
        ON dispatched_orders (message_id, item_name) WHERE message_id IS NOT NULL;
    """)
    run_isolated_ddl("ALTER TABLE customer_accounts ALTER COLUMN contact_person SET DEFAULT '';")
    order_engine.init_schema(run_isolated_ddl)
    knowledge.init_schema(run_isolated_ddl)
    direct_chat.init_schema(run_isolated_ddl)
    catalog.init_schema(run_isolated_ddl)
    reports.init_schema(run_isolated_ddl)
    visitor_chat.init_schema(run_isolated_ddl)
    mailer.init_schema(run_isolated_ddl)
    run_isolated_ddl("""
        CREATE TABLE IF NOT EXISTS stored_files (
            file_key VARCHAR(100) PRIMARY KEY,
            file_name VARCHAR(255) NOT NULL,
            mime_type VARCHAR(100) NOT NULL,
            content BYTEA NOT NULL,
            updated_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
        );
    """)

def start_whatsapp_service():
    global whatsapp_process
    if os.path.exists("whatsapp_service.js"):
        try:
            whatsapp_process = subprocess.Popen(
                ["node", "whatsapp_service.js"],
                stdout=sys.stdout,
                stderr=sys.stderr
            )
        except Exception:
            pass

@asynccontextmanager
async def lifespan(app: FastAPI):
    init_database()
    restore_catalog_from_db()
    start_whatsapp_service()
    scheduler_task = asyncio.create_task(order_scheduler_loop())
    yield
    scheduler_task.cancel()
    global whatsapp_process
    if whatsapp_process:
        whatsapp_process.terminate()
    db_pool.close_pool()

# توثيق الـ API التلقائي (/docs, /openapi.json) معطّل لعدم كشف خريطة المسارات للعموم
app = FastAPI(
    title="FDC Sales CRM", version="24.0.0", lifespan=lifespan,
    docs_url=None, redoc_url=None, openapi_url=None
)

# اللوحة تُخدم من نفس النطاق، لذلك CORS مغلق افتراضياً.
# لفتحه لنطاقات محددة: ALLOWED_ORIGINS=https://a.com,https://b.com
_allowed_origins = [o.strip() for o in os.getenv("ALLOWED_ORIGINS", "").split(",") if o.strip()]
if _allowed_origins:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=_allowed_origins,
        allow_credentials=True,
        allow_methods=["GET", "POST", "DELETE"],
        allow_headers=["Content-Type"],
    )


@app.middleware("http")
async def enforce_server_side_auth(request: Request, call_next):
    """
    بوابة الأمان المركزية:
    - المسارات الداخلية (جلسة الواتساب/Webhook) تتطلب التوكن الداخلي فقط.
    - بقية مسارات /api تتطلب جلسة دخول صالحة بعد التحقق الثنائي.
    """
    kind = security.classify_path(request.url.path)
    if request.method == "OPTIONS" or kind in ("public", "static"):
        return await call_next(request)

    if kind == "internal":
        if not security.is_valid_internal_token(request.headers.get(security.INTERNAL_TOKEN_HEADER)):
            return JSONResponse({"detail": "Forbidden"}, status_code=403)
        return await call_next(request)

    if not security.verify_session_token(request.cookies.get(security.SESSION_COOKIE_NAME)):
        return JSONResponse({"detail": "يجب تسجيل الدخول"}, status_code=401)
    return await call_next(request)

ASSETS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets")


@app.get("/logo.png")
def get_logo():
    """الشعار الرسمي لشركة تنمية الغذاء (PNG بخلفية شفافة)"""
    return FileResponse(os.path.join(ASSETS_DIR, "fdc-logo.png"), media_type="image/png",
                        headers={"Cache-Control": "public, max-age=86400"})


@app.get("/favicon.png")
def get_favicon():
    return FileResponse(os.path.join(ASSETS_DIR, "fdc-mark.png"), media_type="image/png",
                        headers={"Cache-Control": "public, max-age=86400"})

# ----------------- تطبيق الجوال (PWA): تثبيت لوحة التحكم على الشاشة الرئيسية -----------------
APP_MANIFEST = {
    "name": "FDC Sales — لوحة التحكم",
    "short_name": "FDC Sales",
    "description": "Food Development Company sales & orders",
    "lang": "ar", "dir": "rtl",
    "start_url": "/?source=app", "scope": "/", "display": "standalone",
    "background_color": "#F8FAFC", "theme_color": "#3A056A",
    "icons": [
        {"src": "/app-icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any"},
        {"src": "/app-icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any"},
        {"src": "/app-icon-maskable-512.png", "sizes": "512x512", "type": "image/png", "purpose": "maskable"},
    ],
    "shortcuts": [
        {"name": "إضافة طلب يدوي", "url": "/?tab=manual-order", "icons": [{"src": "/app-icon-192.png", "sizes": "192x192"}]},
        {"name": "الطلبيات", "url": "/?tab=smart-orders", "icons": [{"src": "/app-icon-192.png", "sizes": "192x192"}]},
    ],
}

# عامل الخدمة: لا يخزّن أي بيانات API أبداً (بيانات الطلبات والعملاء تبقى على الخادم فقط)،
# فقط واجهة اللوحة والأيقونات حتى يفتح التطبيق بسرعة، مع صفحة "لا يوجد اتصال" عند انقطاع الشبكة
SERVICE_WORKER_JS = r"""
const CACHE = 'fdc-shell-v1';
const SHELL = ['/', '/app-icon-192.png', '/logo.png', '/favicon.png'];
self.addEventListener('install', e => { e.waitUntil(caches.open(CACHE).then(c => c.addAll(SHELL)).then(() => self.skipWaiting())); });
self.addEventListener('activate', e => {
  e.waitUntil(caches.keys().then(ks => Promise.all(ks.filter(k => k !== CACHE).map(k => caches.delete(k)))).then(() => self.clients.claim()));
});
self.addEventListener('fetch', e => {
  const url = new URL(e.request.url);
  if (e.request.method !== 'GET' || url.origin !== location.origin || url.pathname.startsWith('/api/')) return;
  if (e.request.mode === 'navigate') {
    e.respondWith(fetch(e.request).then(r => { const copy = r.clone(); caches.open(CACHE).then(c => c.put('/', copy)); return r; })
      .catch(() => caches.match('/').then(r => r || new Response('<meta charset=utf-8><p style="font-family:sans-serif;padding:2rem">لا يوجد اتصال بالإنترنت — حاول مرة أخرى.</p>', {headers: {'Content-Type': 'text/html; charset=utf-8'}}))));
    return;
  }
  if (SHELL.includes(url.pathname)) e.respondWith(caches.match(e.request).then(r => r || fetch(e.request)));
});
"""


@app.get("/manifest.webmanifest")
def app_manifest():
    return JSONResponse(APP_MANIFEST, media_type="application/manifest+json", headers={"Cache-Control": "public, max-age=3600"})


@app.get("/sw.js")
def service_worker():
    return Response(SERVICE_WORKER_JS, media_type="application/javascript",
                    headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": "/"})


_APP_ICONS = {"/app-icon-192.png": "app-192.png", "/app-icon-512.png": "app-512.png",
              "/app-icon-maskable-512.png": "app-maskable-512.png", "/apple-touch-icon.png": "apple-touch-icon.png"}


@app.get("/app-icon-192.png")
@app.get("/app-icon-512.png")
@app.get("/app-icon-maskable-512.png")
@app.get("/apple-touch-icon.png")
def app_icon(request: Request):
    return FileResponse(os.path.join(ASSETS_DIR, _APP_ICONS[request.url.path]), media_type="image/png",
                        headers={"Cache-Control": "public, max-age=86400"})


# ----------------- نماذج Pydantic -----------------
class Verify2FAPayload(BaseModel):
    code: str

class Setup2FAPayload(BaseModel):
    setup_token: str

class LogisticsGroupPayload(BaseModel):
    language: Optional[str] = None
    group_id: str

class InboundWelcomeConfigPayload(BaseModel):
    is_enabled: bool
    greeting_text: str
    greeting_text_en: Optional[str] = None
    ask_intro: Optional[bool] = None
    smart_replies: Optional[bool] = None

class KeywordsPayload(BaseModel):
    keywords: str

class BulkCampaignItem(BaseModel):
    name: str
    phone: str

class BulkCampaignPayload(BaseModel):
    contacts: List[BulkCampaignItem]
    message_template: str
    include_catalog: bool = False
    custom_attachment_b64: Optional[str] = None
    custom_attachment_name: Optional[str] = None

class CreateCustomerPayload(BaseModel):
    language: Optional[str] = "auto"
    company_name: str
    brand_name: Optional[str] = ""
    sector: Optional[str] = "مطاعم"
    region: Optional[str] = "مسقط"
    phone: str
    contact_person: Optional[str] = ""
    assigned_rep_id: Optional[int] = None
    assigned_rep_name: Optional[str] = ""
    whatsapp_group_id: Optional[str] = ""

class UpdateCustomerPayload(BaseModel):
    language: Optional[str] = "auto"
    company_name: str
    brand_name: Optional[str] = ""
    region: Optional[str] = "مسقط"
    phone: str
    assigned_rep_id: Optional[int] = None
    assigned_rep_name: Optional[str] = ""
    whatsapp_group_id: Optional[str] = ""

class CustomerBranchPayload(BaseModel):
    customer_id: int
    branch_name: str
    branch_phone: Optional[str] = ""
    location_url: Optional[str] = ""
    city: Optional[str] = "مسقط"
    aliases: Optional[str] = ""

class UpdateCustomerBranchPayload(BaseModel):
    branch_name: str
    branch_phone: Optional[str] = ""
    location_url: Optional[str] = ""
    city: Optional[str] = "مسقط"
    aliases: Optional[str] = None  # None = لا تغيير على الأسماء البديلة

class CreateTargetPayload(BaseModel):
    title: str
    customer_id: Optional[int] = None
    customer_name: str
    rep_id: Optional[int] = None
    rep_name: str
    target_value: float
    pipeline_stage: Optional[str] = "LEAD_CONTACT"

class UpdateTargetPayload(BaseModel):
    title: str
    customer_name: str
    rep_name: str
    target_value: float
    pipeline_stage: str

class UpdateRepPayload(BaseModel):
    name: str
    region: str
    phone_number: str
    monthly_target: Optional[float] = 0.0
    status: Optional[str] = "نشط"
    language: Optional[str] = "en"

class UpdateAgentPayload(BaseModel):
    name: str
    listen_scope: Optional[str] = "ALL_GROUPS"
    dispatch_channel: Optional[str] = ""
    system_prompt: str

class UnifiedAgentPayload(BaseModel):
    name: str
    listen_scope: Optional[str] = "ALL_GROUPS"
    dispatch_channel: Optional[str] = ""
    system_prompt: str

class SampleFeedbackPayload(BaseModel):
    status: str
    feedback_notes: Optional[str] = ""

class SampleConvertPOPayload(BaseModel):
    po_number: str
    po_value: Optional[float] = 0.0

class CalendarEventPayload(BaseModel):
    customer_name: str
    rep_name: str
    task_type: str
    scheduled_at: str
    location: Optional[str] = ""
    change_notes: Optional[str] = ""
    route_code: Optional[str] = "R-01"

class CalendarUpdatePayload(BaseModel):
    task_type: str
    route_code: Optional[str] = "R-01"
    scheduled_at: str
    location: Optional[str] = ""
    change_notes: Optional[str] = ""
    execution_status: Optional[str] = "PENDING"

class IncomingWhatsAppMessage(BaseModel):
    chat_id: str
    sender_phone: str
    sender_name: str
    message_text: str
    message_id: Optional[str] = None
    event_type: Optional[str] = "NORMAL"
    shared_location_url: Optional[str] = None
    # حقول المحرك الذكي: رسائل الفريق، الرد المقتبس، والصور/الملفات
    is_from_me: bool = False
    sender_is_staff_hint: bool = False
    sender_is_lid: bool = False  # واتساب أخفى الرقم وأعطى معرّفاً داخلياً بدلاً منه
    quoted_message_id: Optional[str] = None
    quoted_text: Optional[str] = None
    media_base64: Optional[str] = None
    media_mimetype: Optional[str] = None
    media_filename: Optional[str] = None

class SessionSnapshotPayload(BaseModel):
    session_name: str
    snapshot: Dict[str, str]

# ----------------- مسار التحقق 2FA -----------------
def _set_session_cookie(response: Response, username: str):
    response.set_cookie(
        key=security.SESSION_COOKIE_NAME,
        value=security.create_session_token(username),
        max_age=security.SESSION_TTL_SECONDS,
        httponly=True,
        secure=security.COOKIE_SECURE,
        samesite="strict",
        path="/",
    )


@app.get("/api/auth/status")
def auth_status(request: Request):
    """حالة الدخول وحالة تفعيل 2FA لعرض الشاشة المناسبة في اللوحة"""
    authenticated = bool(security.verify_session_token(request.cookies.get(security.SESSION_COOKIE_NAME)))
    two_fa_enabled = False
    conn = get_db_connection()
    if conn:
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT is_2fa_enabled FROM system_auth WHERE username = 'admin';")
                row = cur.fetchone()
                two_fa_enabled = bool(row and row["is_2fa_enabled"])
        finally:
            conn.close()
    return {
        "authenticated": authenticated,
        "two_fa_enabled": two_fa_enabled,
        "setup_available": bool(security.ADMIN_SETUP_TOKEN),
    }


@app.post("/api/auth/2fa/setup")
def setup_2fa(payload: Setup2FAPayload):
    """
    إعداد (أو إعادة ضبط) التحقق الثنائي للمدير.
    يتطلب ADMIN_SETUP_TOKEN المعرّف في Railway؛ يولّد مفتاحاً جديداً ويعرض رمز QR مرة واحدة.
    """
    if not security.ADMIN_SETUP_TOKEN:
        raise HTTPException(status_code=403, detail="إعداد 2FA معطّل: عرّف المتغير ADMIN_SETUP_TOKEN في Railway أولاً")
    if not security.is_valid_setup_token(payload.setup_token):
        security.otp_limiter.record_failure()
        raise HTTPException(status_code=403, detail="توكن الإعداد غير صحيح")
    if security.otp_limiter.is_blocked():
        raise HTTPException(status_code=429, detail="محاولات كثيرة، حاول بعد 5 دقائق")

    conn = get_db_connection()
    if not conn:
        raise HTTPException(status_code=500, detail="قاعدة البيانات غير متاحة")
    try:
        new_secret = pyotp.random_base32()
        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO system_auth (username, totp_secret, is_2fa_enabled) VALUES ('admin', %s, FALSE)
                ON CONFLICT (username) DO UPDATE SET totp_secret = EXCLUDED.totp_secret, is_2fa_enabled = FALSE;
            """, (new_secret,))
        conn.commit()
    finally:
        conn.close()

    otp_uri = pyotp.TOTP(new_secret).provisioning_uri(name="admin", issuer_name="FDC Sales CRM")
    from qrcode.image.pure import PyPNGImage
    buf = io.BytesIO()
    qrcode.make(otp_uri, image_factory=PyPNGImage).save(buf)
    return {
        "status": "PENDING_VERIFICATION",
        "otpauth_uri": otp_uri,
        "qr": "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii"),
    }


@app.post("/api/auth/2fa/verify")
def verify_2fa(payload: Verify2FAPayload):
    if security.otp_limiter.is_blocked():
        return JSONResponse({"detail": "محاولات خاطئة كثيرة، حاول بعد 5 دقائق"}, status_code=429)
    conn = get_db_connection()
    if not conn:
        return JSONResponse({"detail": "قاعدة البيانات غير متاحة"}, status_code=500)
    try:
        clean_code = re.sub(r"\D", "", payload.code or "")
        with conn.cursor() as cur:
            cur.execute("SELECT totp_secret FROM system_auth WHERE username = 'admin';")
            row = cur.fetchone()
            secret = row["totp_secret"] if row else None

        if not secret:
            return JSONResponse({"detail": "لم يتم العثور على مفتاح التوثيق السري"}, status_code=400)

        if len(clean_code) == 6 and pyotp.TOTP(secret).verify(clean_code, valid_window=1):
            with conn.cursor() as cur:
                cur.execute("UPDATE system_auth SET is_2fa_enabled = TRUE WHERE username = 'admin';")
            conn.commit()
            security.otp_limiter.reset()
            response = JSONResponse({"status": "SUCCESS", "message": "تم التحقق بنجاح"})
            _set_session_cookie(response, "admin")
            return response

        security.otp_limiter.record_failure()
        return JSONResponse({"detail": "رمز التحقق غير صحيح أو انتهت صلاحيته"}, status_code=401)
    finally:
        conn.close()


@app.post("/api/auth/logout")
def logout():
    response = JSONResponse({"status": "LOGGED_OUT"})
    response.delete_cookie(security.SESSION_COOKIE_NAME, path="/")
    return response

# ----------------- الكلمات المفتاحية الحية -----------------
@app.get("/api/system/trigger-keywords")
def get_trigger_keywords():
    conn = get_db_connection()
    if not conn:
        return {"keywords": ""}
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT key_value FROM system_config WHERE key_name = 'order_trigger_keywords';")
            row = cur.fetchone()
            default_kw = "box, boxes, cartoon, carton, cartons, ctn, odare, order, orders, potato, buns, bun, bread, brioche, طلب, طلبية, طلبيات, كرتون, كراتين, كرتونين, حبة, حبات, اوردر, أوردر, صلالة, مسقط"
            return {"keywords": row["key_value"] if row and row["key_value"] else default_kw}
    finally:
        conn.close()

@app.post("/api/system/trigger-keywords")
def save_trigger_keywords(payload: KeywordsPayload):
    conn = get_db_connection()
    if not conn:
        raise HTTPException(status_code=500, detail="Database unreachable")
    try:
        with conn.cursor() as cur:
            cur.execute("""
            INSERT INTO system_config (key_name, key_value) VALUES ('order_trigger_keywords', %s)
            ON CONFLICT (key_name) DO UPDATE SET key_value = EXCLUDED.key_value;
            """, (payload.keywords.strip(),))
            conn.commit()
            return {"status": "SUCCESS"}
    finally:
        conn.close()

# ----------------- إعدادات الرد الترحيبي والكتالوج -----------------
@app.get("/api/exhibition/config")
def get_inbound_welcome_config():
    conn = get_db_connection()
    if not conn:
        return {"is_enabled": False, "greeting_text": "", "has_catalog": False}
    try:
        with conn.cursor() as cur:
            cur.execute("""SELECT key_name, key_value FROM system_config WHERE key_name IN
                           ('exhibition_auto_reply_enabled', 'exhibition_greeting_text', 'exhibition_smart_replies',
                            'exhibition_file_name', 'exhibition_greeting_text_en', 'exhibition_ask_intro');""")
            rows = {r["key_name"]: r["key_value"] for r in cur.fetchall()}
            info = exhibition_file_info()
            return {
                "is_enabled": rows.get("exhibition_auto_reply_enabled") == "true",
                "greeting_text": rows.get("exhibition_greeting_text", "أهلاً وسهلاً بك في شركة تنمية الغذاء. يسعدنا تواصلك معنا ونرفق لك كتالوج وقائمة منتجات المخبوزات الصناعية المعتمدة لدينا."),
                "greeting_text_en": rows.get("exhibition_greeting_text_en", ""),
                "ask_intro": rows.get("exhibition_ask_intro", "true") != "false",
                "smart_replies": rows.get("exhibition_smart_replies", "true") != "false",
                "has_catalog": bool(info),
                "file_name": (info or {}).get("name", ""),
                "ai_enabled": ai_client.is_enabled(),
            }
    finally:
        conn.close()

@app.post("/api/exhibition/config")
def save_inbound_welcome_config(payload: InboundWelcomeConfigPayload):
    conn = get_db_connection()
    if not conn:
        raise HTTPException(status_code=500, detail="Database unreachable")
    try:
        with conn.cursor() as cur:
            cur.execute("""
            INSERT INTO system_config (key_name, key_value) VALUES 
            ('exhibition_auto_reply_enabled', %s),
            ('exhibition_greeting_text', %s)
            ON CONFLICT (key_name) DO UPDATE SET key_value = EXCLUDED.key_value;
            """, (str(payload.is_enabled).lower(), payload.greeting_text.strip()))
            if payload.ask_intro is not None:
                cur.execute("""INSERT INTO system_config (key_name, key_value) VALUES ('exhibition_ask_intro', %s)
                               ON CONFLICT (key_name) DO UPDATE SET key_value = EXCLUDED.key_value;""",
                            ("true" if payload.ask_intro else "false",))
            if payload.greeting_text_en is not None:
                cur.execute("""INSERT INTO system_config (key_name, key_value) VALUES ('exhibition_greeting_text_en', %s)
                               ON CONFLICT (key_name) DO UPDATE SET key_value = EXCLUDED.key_value;""",
                            (payload.greeting_text_en.strip(),))
            if payload.smart_replies is not None:
                cur.execute("""INSERT INTO system_config (key_name, key_value) VALUES ('exhibition_smart_replies', %s)
                               ON CONFLICT (key_name) DO UPDATE SET key_value = EXCLUDED.key_value;""",
                            ("true" if payload.smart_replies else "false",))
            conn.commit()
            return {"status": "SUCCESS"}
    finally:
        conn.close()

class LidMapPayload(BaseModel):
    lid: str
    phone: str


@app.post("/api/internal/lid-map")
def save_lid_map(payload: LidMapPayload):
    """من خدمة الواتساب: ربط معرّف واتساب الداخلي برقم الهاتف الحقيقي"""
    conn = get_db_connection()
    if not conn:
        return {"status": "DB_DOWN"}
    try:
        with conn.cursor() as cur:
            filled = visitor_chat.save_lid_mapping(cur, payload.lid, payload.phone)
        conn.commit()
        if filled:
            logger.info(f"[LID] phone filled for {filled} visitor(s)")
        return {"status": "OK", "filled": filled}
    finally:
        conn.close()


@app.get("/catalog")
def public_exhibition_catalog():
    """رابط عام لملف المعرض (بديل عند تعذّر إرساله كملف في واتساب)"""
    info = exhibition_file_info()
    if not info:
        raise HTTPException(status_code=404, detail="Not found")
    return FileResponse(info["path"], media_type=info["mime"], filename=info["name"],
                        headers={"Cache-Control": "public, max-age=600"})


@app.get("/api/exhibition/contacts/{chat_id}/messages")
def exhibition_contact_messages(chat_id: str):
    """محادثة الزائر كاملة: ما كتبه، وما رد به البوت، وردود الفريق اليدوية"""
    conn = get_db_connection()
    if not conn:
        return []
    try:
        with conn.cursor() as cur:
            return visitor_chat.transcript(cur, chat_id)
    finally:
        conn.close()


@app.get("/api/exhibition/contacts")
def list_exhibition_contacts():
    conn = get_db_connection()
    if not conn:
        return []
    try:
        with conn.cursor() as cur:
            return visitor_chat.list_contacts(cur)
    finally:
        conn.close()


@app.get("/api/exhibition/contacts.xlsx")
def export_exhibition_contacts():
    conn = get_db_connection()
    if not conn:
        raise HTTPException(status_code=500, detail="Database unreachable")
    try:
        with conn.cursor() as cur:
            data = visitor_chat.contacts_xlsx(visitor_chat.list_contacts(cur, 5000))
    finally:
        conn.close()
    return Response(content=data, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": 'attachment; filename="FDC_exhibition_leads.xlsx"'})


@app.post("/api/exhibition/upload-catalog")
async def upload_catalog_file(file: UploadFile = File(...)):
    content = await file.read()
    if len(content) > MAX_CATALOG_BYTES:
        raise HTTPException(status_code=400, detail="حجم الملف يتجاوز 15 ميجابايت")
    # PDF أو صورة (JPG/PNG): يُتحقق من محتوى الملف نفسه وليس الامتداد فقط
    if content.startswith(b"%PDF"):
        mime = "application/pdf"
    elif content.startswith(b"\xff\xd8\xff"):
        mime = "image/jpeg"
    elif content.startswith(b"\x89PNG"):
        mime = "image/png"
    else:
        raise HTTPException(status_code=400, detail="يرجى رفع ملف PDF أو صورة JPG/PNG")
    # الحفظ في قاعدة البيانات أولاً (دائم)، ثم نسخة على القرص للإرسال السريع
    conn = get_db_connection()
    if not conn:
        raise HTTPException(status_code=500, detail="Database unreachable")
    try:
        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO stored_files (file_key, file_name, mime_type, content, updated_at)
                VALUES ('catalog_pdf', %s, %s, %s, NOW())
                ON CONFLICT (file_key) DO UPDATE SET file_name = EXCLUDED.file_name, mime_type = EXCLUDED.mime_type,
                    content = EXCLUDED.content, updated_at = NOW();
            """, (os.path.basename(file.filename or "FDC_Catalogue.pdf")[:200], mime, psycopg2.Binary(content)))
        conn.commit()
    finally:
        conn.close()
    with open(CATALOG_FILE_PATH, "wb") as f:
        f.write(content)
    return {"status": "SUCCESS", "filename": file.filename, "size_kb": len(content) // 1024}

# ----------------- الإرسال الجماعي الآمن ضد الحظر -----------------
@app.post("/api/campaigns/send-bulk")
async def send_bulk_campaign(payload: BulkCampaignPayload):
    if not payload.contacts:
        raise HTTPException(status_code=400, detail="قائمة الأرقام فارغة")

    async def run_safe_campaign():
        for contact in payload.contacts:
            name = contact.name.strip()
            phone = contact.phone.strip()
            personalized_text = payload.message_template.replace("{name}", name)

            if payload.custom_attachment_b64:
                file_bytes = base64.b64decode(payload.custom_attachment_b64)
                await send_whatsapp_document(phone, personalized_text, file_bytes, payload.custom_attachment_name or "Offer.pdf")
            elif payload.include_catalog and os.path.exists(CATALOG_FILE_PATH):
                with open(CATALOG_FILE_PATH, "rb") as f:
                    pdf_bytes = f.read()
                await send_whatsapp_document(phone, personalized_text, pdf_bytes, "Food_Development_Catalog.pdf")
            else:
                await send_whatsapp_direct(phone, personalized_text)

            jitter_delay = random.uniform(18.0, 32.0)
            await asyncio.sleep(jitter_delay)

    asyncio.create_task(run_safe_campaign())
    return {
        "status": "QUEUED",
        "total_contacts": len(payload.contacts),
        "message": f"تمت جدولة إرسال {len(payload.contacts)} رسالة بتأخير أمني ذكي ضد الحظر."
    }

# ----------------- مسار المطابقة الشاملة واسترجاع الطلبيات الفائتة -----------------
@app.post("/api/analytics/reconcile-missed-orders")
async def reconcile_missed_orders():
    """
    محرك المطابقة الشامل: يمشط كافة الرسائل المخزنة في whatsapp_logs ويربطها بالعملاء
    حتى لو كانت مسجلة كـ 'محادثة مباشرة'، ويسجل أي طلبية فائتة بدقة تامة في الإحصائيات.
    """
    conn = get_db_connection()
    if not conn:
        raise HTTPException(status_code=500, detail="Database unreachable")

    recovered_count = 0
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT id, company_name, brand_name, phone, whatsapp_group_id FROM customer_accounts;")
            customers = cur.fetchall()

            cur.execute("""
                SELECT id, created_at, sender_name, sender_phone, channel_name, message_body 
                FROM whatsapp_logs 
                WHERE message_body ~* '(box|boxes|carton|cartons|ctn|كرتون|كراتين|طلب|طلبية|potato|brioche|bun|buns)'
                ORDER BY id ASC;
            """)
            potential_logs = cur.fetchall()

            for log_entry in potential_logs:
                text = log_entry["message_body"].strip()
                fake_msg_id = f"reconciled-log-{log_entry['id']}"

                cur.execute("SELECT id FROM dispatched_orders WHERE message_id = %s;", (fake_msg_id,))
                if cur.fetchone():
                    continue

                matched_cust = None
                s_phone = re.sub(r'[^0-9]', '', log_entry.get("sender_phone") or "")
                ch_name = (log_entry.get("channel_name") or "").lower()

                for c in customers:
                    c_phone = re.sub(r'[^0-9]', '', c.get("phone") or "")
                    c_group = re.sub(r'[^0-9]', '', c.get("whatsapp_group_id") or "")
                    c_comp = (c.get("company_name") or "").lower()
                    c_brand = (c.get("brand_name") or "").lower()

                    if c_comp and c_comp in ch_name:
                        matched_cust = c
                        break
                    if c_brand and len(c_brand) > 2 and c_brand in ch_name:
                        matched_cust = c
                        break
                    if c_brand and len(c_brand) > 2 and c_brand in text.lower():
                        matched_cust = c
                        break
                    if s_phone and c_phone and (s_phone.endswith(c_phone[-8:]) or c_phone.endswith(s_phone[-8:])):
                        matched_cust = c
                        break
                    if c_group and c_group in ch_name:
                        matched_cust = c
                        break

                if not matched_cust:
                    continue

                is_order = await classify_order_intent(text)
                if not is_order:
                    continue

                cur.execute("SELECT * FROM customer_branches WHERE customer_id = %s;", (matched_cust["id"],))
                branches = cur.fetchall()

                _, branch_name, extracted_date, order_items, _ = await format_dispatch_order_en(
                    text, matched_cust, log_entry.get("sender_phone", ""), log_entry.get("sender_name", ""), branches
                )

                order_date_str = log_entry["created_at"].strftime("%d/%m/%Y") if log_entry.get("created_at") else extracted_date

                save_dispatched_order_items(
                    matched_cust["id"], matched_cust["company_name"], branch_name, order_date_str, order_items, message_id=fake_msg_id
                )
                recovered_count += 1

        conn.commit()
        return {
            "status": "SUCCESS",
            "recovered_count": recovered_count,
            "message": f"تمت مطابقة السجلات الشاملة بنجاح، واسترجاع وإدراج {recovered_count} طلبية فائتة إلى الإحصائيات."
        }
    finally:
        conn.close()

# ----------------- رادار الواتساب ومعالجة التعديل والحذف واستبعاد المندوبين -----------------
def resolve_logistics_target(cur, conf: dict) -> str:
    """
    تحديد مجموعة اللوجستيك التي تُوجَّه إليها أوامر التوريد:
    1. القيمة المحفوظة من شاشة الإعدادات (logistics_group_id).
    2. وإلا: قناة التوجيه لأول وكيل ذكي مفعّل لديه dispatch_channel.
    """
    target = (conf.get("logistics_group_id") or "").strip()
    if target:
        return target
    try:
        cur.execute("""
            SELECT dispatch_channel FROM ai_agents
            WHERE is_active = TRUE AND COALESCE(TRIM(dispatch_channel), '') <> ''
            ORDER BY id ASC LIMIT 1;
        """)
        row = cur.fetchone()
        return (row["dispatch_channel"] or "").strip() if row else ""
    except Exception as e:
        logger.warning(f"Could not resolve logistics target from agents: {e}")
        return ""


@app.get("/api/system/logistics-group")
def get_logistics_group():
    conn = get_db_connection()
    if not conn:
        return {"group_id": "", "effective_target": ""}
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT key_name, key_value FROM system_config;")
            conf = {r["key_name"]: r["key_value"] for r in cur.fetchall()}
            return {
                "group_id": conf.get("logistics_group_id", ""),
                "effective_target": resolve_logistics_target(cur, conf),
                "language": i18n.norm(conf.get("logistics_language")),
            }
    finally:
        conn.close()


@app.post("/api/system/logistics-group")
def save_logistics_group(payload: LogisticsGroupPayload):
    group_id = payload.group_id.strip()
    if group_id and not re.fullmatch(r"[0-9]+(-[0-9]+)?(@g\.us|@s\.whatsapp\.net)?", group_id):
        raise HTTPException(status_code=400, detail="صيغة معرّف المجموعة غير صحيحة (مثال: 120363000000000000@g.us)")
    conn = get_db_connection()
    if not conn:
        raise HTTPException(status_code=500, detail="Database unreachable")
    try:
        with conn.cursor() as cur:
            cur.execute("""
            INSERT INTO system_config (key_name, key_value) VALUES ('logistics_group_id', %s)
            ON CONFLICT (key_name) DO UPDATE SET key_value = EXCLUDED.key_value;
            """, (group_id,))
            if payload.language:
                cur.execute("""INSERT INTO system_config (key_name, key_value) VALUES ('logistics_language', %s)
                               ON CONFLICT (key_name) DO UPDATE SET key_value = EXCLUDED.key_value;""",
                            (i18n.norm(payload.language),))
            conn.commit()
            return {"status": "SUCCESS", "group_id": group_id}
    finally:
        conn.close()


@app.get("/api/whatsapp/groups")
async def list_whatsapp_groups():
    """قائمة مجموعات الواتساب المتصلة لاختيار مجموعة اللوجستيك من الواجهة"""
    try:
        async with httpx.AsyncClient() as client:
            resp = await client.get("http://127.0.0.1:3001/groups", timeout=8.0)
            if resp.status_code == 200:
                return resp.json()
    except Exception as e:
        logger.warning(f"Could not fetch WhatsApp groups: {e}")
    return []


# ======================= الطلبيات الذكية =======================

class OrderProfilePayload(BaseModel):
    product_aliases: Optional[str] = ""
    default_branch: Optional[str] = ""
    default_unit: Optional[str] = "Cartons"
    ai_notes: Optional[str] = ""
    lead_days: Optional[int] = 1
    reminder_enabled: Optional[bool] = False
    reminder_days: Optional[str] = "0,1,2,3,4,5,6"
    reminder_time: Optional[str] = "09:00"
    reminder_text: Optional[str] = ""
    reminder_frequency: Optional[str] = "daily"
    products: Optional[List[dict]] = None
    auto_reply_enabled: Optional[bool] = True
    share_prices_with_bot: Optional[bool] = None


class AssistantSettingsPayload(BaseModel):
    admin_alert_phone: Optional[str] = ""
    admin_language: Optional[str] = None
    auto_reply_enabled: Optional[bool] = False
    auto_reports_enabled: Optional[bool] = True
    direct_auto_reply_enabled: Optional[bool] = None  # None = لا تغيير


class KnowledgeTextPayload(BaseModel):
    title: str
    content: str


class IssueStatusPayload(BaseModel):
    status: str


async def dispatch_actions(actions: list):
    """إرسال رسائل المحرك (للمجموعة أو للوجستيك أو للمندوب) عبر خدمة الواتساب"""
    for a in actions or []:
        if a.get("to") and a.get("file_path") and os.path.exists(a["file_path"]):
            with open(a["file_path"], "rb") as f:
                await send_whatsapp_document(a["to"], a.get("caption") or "", f.read(), a.get("file_name") or "document.pdf")
        elif a.get("to") and a.get("text"):
            await send_whatsapp_direct(a["to"], a["text"])


def _load_customer(cur, customer_id: int) -> Optional[dict]:
    cur.execute("SELECT id, company_name, brand_name, phone, assigned_rep_id, whatsapp_group_id, language FROM customer_accounts WHERE id = %s;",
                (customer_id,))
    row = cur.fetchone()
    return dict(row) if row else None


def _current_logistics_target(cur) -> str:
    cur.execute("SELECT key_name, key_value FROM system_config;")
    return resolve_logistics_target(cur, {r["key_name"]: r["key_value"] for r in cur.fetchall()})


async def _resolve_pending_by_id(pending_id: int, approve: bool, resolved_by: str) -> dict:
    conn = get_db_connection()
    if not conn:
        raise HTTPException(status_code=500, detail="Database unreachable")
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM pending_order_confirmations WHERE id = %s;", (pending_id,))
            pending = cur.fetchone()
            if not pending:
                raise HTTPException(status_code=404, detail="الطلب غير موجود")
            pending = dict(pending)
            if pending["status"] != "pending":
                return {"status": pending["status"], "already_resolved": True, "resolved_by": pending.get("resolved_by")}
            customer = _load_customer(cur, pending["customer_id"])
            profile = order_engine.load_profile(cur, pending["customer_id"])
            actions = order_engine.resolve_pending(
                cur, pending, approve, resolved_by, customer, profile, _current_logistics_target(cur),
                # العميل سُئل في المجموعة (أو طلب تأكيد التوفر): نغلق السؤال برسالة قصيرة عند الاعتماد
                announce_in_group=True)
        conn.commit()
    finally:
        conn.close()
    await dispatch_actions(actions)
    return {"status": "approved" if approve else "rejected"}


@app.get("/api/orders/pending")
def list_pending_orders():
    conn = get_db_connection()
    if not conn:
        return []
    try:
        with conn.cursor() as cur:
            order_engine.expire_old_pending(cur)
            conn.commit()
            cur.execute("""
                SELECT p.id, p.customer_id, c.company_name, p.proposal, p.question_text, p.status, p.created_at
                FROM pending_order_confirmations p JOIN customer_accounts c ON c.id = p.customer_id
                WHERE p.status = 'pending' ORDER BY p.created_at DESC LIMIT 50;
            """)
            return cur.fetchall()
    finally:
        conn.close()


@app.post("/api/orders/pending/{pending_id}/approve")
async def approve_pending_order(pending_id: int):
    return await _resolve_pending_by_id(pending_id, True, "dashboard:admin")


@app.post("/api/orders/pending/{pending_id}/reject")
async def reject_pending_order(pending_id: int):
    return await _resolve_pending_by_id(pending_id, False, "dashboard:admin")


# ----------------- مسار الاعتماد: إدخال البيانات ← المالية ← اللوجستيك -----------------
class OrderRoutingPayload(BaseModel):
    data_entry_target: str = ""
    data_entry_language: Optional[str] = None
    group_silent: Optional[bool] = None


class SubmissionDecisionPayload(BaseModel):
    erp_order_no: str = ""
    reason: str = ""


def _normalize_target(value: str, label: str) -> str:
    """مجموعة (120363...@g.us) أو رقم هاتف (968...)؛ فارغ = تعطيل"""
    v = (value or "").strip().replace(" ", "")
    if not v:
        return ""
    if v.endswith("@g.us") or "-" in v.split("@")[0]:
        if not re.fullmatch(r"[0-9]+(-[0-9]+)?@g\.us", v if v.endswith("@g.us") else v + "@g.us"):
            raise HTTPException(status_code=400, detail=f"صيغة معرّف مجموعة {label} غير صحيحة")
        return v if v.endswith("@g.us") else v + "@g.us"
    digits = re.sub(r"[^0-9]", "", v.split("@")[0])
    if len(digits) > 15:
        return digits + "@g.us"
    if len(digits) < 8:
        raise HTTPException(status_code=400, detail=f"رقم {label} غير صحيح (مثال: 96890000000)")
    return digits


@app.get("/api/system/order-routing")
def get_order_routing():
    conn = get_db_connection()
    if not conn:
        return {"data_entry_target": "", "logistics_target": ""}
    try:
        with conn.cursor() as cur:
            return {"data_entry_target": order_engine.data_entry_target(cur),
                    "data_entry_language": order_engine.data_entry_language(cur),
                    "group_silent": order_engine.group_silent(cur),
                    "logistics_target": _current_logistics_target(cur)}
    finally:
        conn.close()


@app.post("/api/system/order-routing")
def save_order_routing(payload: OrderRoutingPayload):
    target = _normalize_target(payload.data_entry_target, "إدخال البيانات")
    conn = get_db_connection()
    if not conn:
        raise HTTPException(status_code=500, detail="Database unreachable")
    try:
        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO system_config (key_name, key_value) VALUES ('data_entry_target', %s)
                ON CONFLICT (key_name) DO UPDATE SET key_value = EXCLUDED.key_value;
            """, (target,))
            if payload.group_silent is not None:
                cur.execute("""INSERT INTO system_config (key_name, key_value) VALUES ('group_silent', %s)
                               ON CONFLICT (key_name) DO UPDATE SET key_value = EXCLUDED.key_value;""",
                            ("true" if payload.group_silent else "false",))
            if payload.data_entry_language:
                cur.execute("""INSERT INTO system_config (key_name, key_value) VALUES ('data_entry_language', %s)
                               ON CONFLICT (key_name) DO UPDATE SET key_value = EXCLUDED.key_value;""",
                            (i18n.norm(payload.data_entry_language),))
        conn.commit()
        return {"status": "SUCCESS", "data_entry_target": target}
    finally:
        conn.close()


class DigestSettingsPayload(BaseModel):
    mode: str = "digest"
    times: str = "16:00"
    pdf: Optional[bool] = None
    pdf_language: Optional[str] = None


@app.get("/api/orders/logistics-digest")
def get_logistics_digest():
    """معاينة ملخص الطلبات المعتمدة القادم + الإعدادات"""
    conn = get_db_connection()
    if not conn:
        return {}
    try:
        with conn.cursor() as cur:
            text, items = order_approval.build_digest(cur, order_engine.logistics_language(cur))
            return {"mode": order_engine.logistics_mode(cur), "times": ", ".join(order_engine.digest_times(cur)),
                    "pdf": order_engine.get_setting(cur, "logistics_pdf", "true") != "false",
                    "pdf_language": order_approval.pdf_language(cur),
                    "next": order_engine.next_digest_label(cur), "pending": len([i for i in items if i["state"]]),
                    "preview": text}
    finally:
        conn.close()


@app.get("/api/orders/logistics-digest.pdf")
def preview_logistics_digest_pdf():
    """معاينة ملف PDF للملخص القادم دون إرساله (أو آخر الطلبات المعتمدة إن لم يوجد جديد)"""
    conn = get_db_connection()
    if not conn:
        raise HTTPException(status_code=500, detail="Database unreachable")
    try:
        with conn.cursor() as cur:
            lang = order_approval.pdf_language(cur)
            items = [i for i in order_approval.digest_items(cur) if i["state"]]
            if not items:
                raise HTTPException(status_code=404, detail="لا توجد طلبات معتمدة جديدة لعرضها")
            data = order_approval.digest_pdf_bytes(cur, items, lang)
    finally:
        conn.close()
    return Response(content=data, media_type="application/pdf",
                    headers={"Content-Disposition": 'inline; filename="FDC_Approved_Orders_preview.pdf"'})


@app.post("/api/orders/logistics-digest/settings")
def save_logistics_digest_settings(payload: DigestSettingsPayload):
    mode = "immediate" if payload.mode == "immediate" else "digest"
    conn = get_db_connection()
    if not conn:
        raise HTTPException(status_code=500, detail="Database unreachable")
    try:
        with conn.cursor() as cur:
            pairs = [("logistics_mode", mode), ("logistics_digest_times", payload.times.strip())]
            if payload.pdf is not None:
                pairs.append(("logistics_pdf", "true" if payload.pdf else "false"))
            if payload.pdf_language:
                pairs.append(("logistics_pdf_language", "ar" if payload.pdf_language == "ar" else "en"))
            for k, v in pairs:
                cur.execute("""INSERT INTO system_config (key_name, key_value) VALUES (%s, %s)
                               ON CONFLICT (key_name) DO UPDATE SET key_value = EXCLUDED.key_value;""", (k, v))
            times = order_engine.digest_times(cur)
            if mode == "digest" and not times:
                raise HTTPException(status_code=400, detail="أدخل موعداً واحداً على الأقل بصيغة 16:00")
        conn.commit()
        return {"status": "SUCCESS", "mode": mode, "times": ", ".join(times)}
    finally:
        conn.close()


@app.post("/api/orders/logistics-digest/send")
async def send_logistics_digest_now():
    conn = get_db_connection()
    if not conn:
        raise HTTPException(status_code=500, detail="Database unreachable")
    try:
        with conn.cursor() as cur:
            target = _current_logistics_target(cur)
            emails = mailer.parse_recipients(order_engine.get_setting(cur, "logistics_emails"))
            if not target and not emails:
                raise HTTPException(status_code=400, detail="حدد وجهة اللوجستيك (واتساب أو بريد) أولاً")
            cur.execute("SELECT COALESCE(MAX(id), 0) AS m FROM email_outbox;")
            before = cur.fetchone()["m"]
            actions = order_approval.send_digest(cur, target)
            cur.execute("SELECT COUNT(*) AS n FROM email_outbox WHERE id > %s;", (before,))
            queued_mail = cur.fetchone()["n"]
        conn.commit()
    finally:
        conn.close()
    await dispatch_actions(actions)
    if queued_mail:
        await mailer.flush(get_db_connection)
    return {"status": "SENT" if (actions or queued_mail) else "NOTHING_TO_SEND"}


class EmailSettingsPayload(BaseModel):
    data_entry_emails: str = ""
    logistics_emails: str = ""


class EmailTestPayload(BaseModel):
    to: str


@app.get("/api/system/email-settings")
def get_email_settings():
    conn = get_db_connection()
    if not conn:
        return {}
    try:
        with conn.cursor() as cur:
            cur.execute("""SELECT COUNT(*) FILTER (WHERE status = 'queued') AS queued,
                                  COUNT(*) FILTER (WHERE status = 'failed') AS failed FROM email_outbox;""")
            q = dict(cur.fetchone())
            cur.execute("SELECT last_error FROM email_outbox WHERE last_error <> '' ORDER BY id DESC LIMIT 1;")
            err = cur.fetchone()
            return {"method": mailer.method(), "sender": os.getenv("MS_SENDER_EMAIL") or os.getenv("SMTP_FROM") or os.getenv("SMTP_USER") or "",
                    "data_entry_emails": order_engine.get_setting(cur, "data_entry_emails"),
                    "logistics_emails": order_engine.get_setting(cur, "logistics_emails"),
                    "queued": q["queued"], "failed": q["failed"], "last_error": (err or {}).get("last_error", "")}
    finally:
        conn.close()


@app.post("/api/system/email-settings")
def save_email_settings(payload: EmailSettingsPayload):
    values = {}
    for key in ("data_entry_emails", "logistics_emails"):
        raw = getattr(payload, key)
        parsed = mailer.parse_recipients(raw)
        bad = [x for x in re.split(r"[,;\s]+", raw or "") if x.strip() and not mailer.EMAIL_RE.match(x.strip())]
        if bad:
            raise HTTPException(status_code=400, detail=f"عنوان بريد غير صحيح: {bad[0]}")
        values[key] = ", ".join(parsed)
    conn = get_db_connection()
    if not conn:
        raise HTTPException(status_code=500, detail="Database unreachable")
    try:
        with conn.cursor() as cur:
            for k, v in values.items():
                cur.execute("""INSERT INTO system_config (key_name, key_value) VALUES (%s, %s)
                               ON CONFLICT (key_name) DO UPDATE SET key_value = EXCLUDED.key_value;""", (k, v))
        conn.commit()
        return {"status": "SUCCESS", **values}
    finally:
        conn.close()


@app.post("/api/system/email-test")
async def send_test_email(payload: EmailTestPayload):
    to = mailer.parse_recipients(payload.to)
    if not to:
        raise HTTPException(status_code=400, detail="أدخل عنوان بريد صحيحاً")
    if not mailer.is_configured():
        raise HTTPException(status_code=400, detail="البريد غير مضبوط بعد: أضف متغيرات MS_* (أو SMTP_*) في Railway")
    try:
        await mailer.send_now(to, "FD-Sales — test email / رسالة تجريبية",
                              mailer.wrap_html("FD-Sales", "<p>✅ Email is working. / البريد يعمل بنجاح.</p>", False))
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"فشل الإرسال: {str(e)[:300]}")
    return {"status": "SENT", "method": mailer.method()}


@app.get("/api/orders/submissions")
def list_order_submissions(scope: str = "open"):
    conn = get_db_connection()
    if not conn:
        return []
    try:
        with conn.cursor() as cur:
            return order_approval.list_submissions(cur, "open" if scope == "open" else "all")
    finally:
        conn.close()


async def _decide_submission(sid: int, approve: bool, payload: SubmissionDecisionPayload) -> dict:
    conn = get_db_connection()
    if not conn:
        raise HTTPException(status_code=500, detail="Database unreachable")
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT status, erp_order_no, batch_id, kind FROM order_submissions WHERE id = %s;", (sid,))
            row = cur.fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="الطلب غير موجود")
            if row["status"] not in order_approval.OPEN_STATUSES:
                return {"status": row["status"], "already_resolved": True}
            number = payload.erp_order_no.strip()
            if approve and row["kind"] != "cancel" and not (number or row["erp_order_no"]):
                cur.execute("SELECT erp_order_no FROM order_batches WHERE id = %s;", (row["batch_id"],))
                if not (cur.fetchone() or {}).get("erp_order_no"):
                    raise HTTPException(status_code=400, detail="أدخل رقم الطلب في النظام قبل الاعتماد")
            if approve:
                actions = order_approval.approve_submission(cur, sid, number, "dashboard:admin", _current_logistics_target(cur),
                                                            order_engine.data_entry_target(cur))
            else:
                actions = order_approval.reject_submission(cur, sid, "dashboard:admin", payload.reason.strip(),
                                                           order_engine.data_entry_target(cur))
        conn.commit()
    finally:
        conn.close()
    await dispatch_actions(actions)
    return {"status": "approved" if approve else "rejected"}


class ManualOrderLine(BaseModel):
    branch: str = ""
    product: str
    quantity: float
    unit: str = ""


class ManualOrderPayload(BaseModel):
    order_type: str = "registered"          # registered | cash
    customer_id: Optional[int] = None
    cash_name: str = ""
    cash_phone: str = ""
    delivery_date: str = ""
    lines: List[ManualOrderLine] = []
    po_reference: str = ""
    contact_name: str = ""
    contact_phone: str = ""
    location_url: str = ""
    notes: str = ""


def _digits(v: str) -> str:
    d = re.sub(r"\D", "", v or "")
    return ("968" + d) if len(d) == 8 else d   # رقم عماني محلي من 8 خانات


@app.get("/api/orders/manual/cash-customers")
def list_cash_customers():
    conn = get_db_connection()
    if not conn:
        raise HTTPException(status_code=500, detail="Database unreachable")
    try:
        with conn.cursor() as cur:
            cur.execute("""SELECT id, company_name, phone FROM customer_accounts
                           WHERE account_type = 'cash' ORDER BY company_name;""")
            return cur.fetchall()
    finally:
        conn.close()


@app.post("/api/orders/manual")
async def create_manual_order(payload: ManualOrderPayload):
    """
    إدخال طلب يدوياً من لوحة التحكم:
    - عميل مسجل: يُختار من قائمة العملاء وفروعه
    - بيع نقدي: عميل غير مسجل؛ يُنشأ له سجل بسيط (أو يُعاد استخدامه برقم الهاتف) حتى تبقى قاعدة
      "طلب واحد لكل عميل لكل تاريخ تسليم" والتقارير تعمل كالمعتاد
    ثم يمر الطلب بنفس المسار: إدخال البيانات ← المالية ← اللوجستيك
    """
    otype = "cash" if payload.order_type == "cash" else "registered"
    lines = [l for l in payload.lines if l.product.strip() and l.quantity > 0]
    if not lines:
        raise HTTPException(status_code=400, detail="أضف صنفاً واحداً على الأقل بكمية أكبر من صفر")
    if payload.delivery_date:
        try:
            d = date.fromisoformat(payload.delivery_date[:10])
        except ValueError:
            raise HTTPException(status_code=400, detail="تاريخ التسليم غير صحيح")
        today = order_engine.today_local()
        if not (today - timedelta(days=1) <= d <= today + timedelta(days=30)):
            raise HTTPException(status_code=400, detail="تاريخ التسليم يجب أن يكون خلال 30 يوماً")
    conn = get_db_connection()
    if not conn:
        raise HTTPException(status_code=500, detail="Database unreachable")
    try:
        with conn.cursor() as cur:
            if otype == "registered":
                if not payload.customer_id:
                    raise HTTPException(status_code=400, detail="اختر العميل")
                cur.execute("SELECT * FROM customer_accounts WHERE id = %s;", (payload.customer_id,))
                customer = cur.fetchone()
                if not customer:
                    raise HTTPException(status_code=404, detail="العميل غير موجود")
            else:
                name, phone = payload.cash_name.strip()[:150], _digits(payload.cash_phone)[:30]
                if not name:
                    raise HTTPException(status_code=400, detail="اكتب اسم العميل النقدي")
                customer = None
                if payload.customer_id:
                    cur.execute("SELECT * FROM customer_accounts WHERE id = %s AND account_type = 'cash';",
                                (payload.customer_id,))
                    customer = cur.fetchone()
                if not customer and phone:
                    cur.execute("SELECT * FROM customer_accounts WHERE account_type = 'cash' AND phone = %s LIMIT 1;", (phone,))
                    customer = cur.fetchone()
                if not customer:
                    cur.execute("""SELECT * FROM customer_accounts WHERE account_type = 'cash'
                                   AND lower(company_name) = lower(%s) AND coalesce(phone,'') IN ('', %s) LIMIT 1;""",
                                (name, phone))
                    customer = cur.fetchone()
                if not customer:
                    cur.execute("""INSERT INTO customer_accounts (company_name, sector, contact_person, phone, status, account_type, notes)
                                   VALUES (%s, 'Cash Sales', %s, %s, 'نشط', 'cash', 'Created from manual cash order')
                                   RETURNING *;""",
                                (name, payload.contact_name.strip()[:150] or name, phone))
                    customer = cur.fetchone()

            profile = order_engine.load_profile(cur, customer["id"])
            proposal = {
                "kind": "new_order",
                "delivery_date": payload.delivery_date,
                # الفروع تُكتب كما أدخلها الموظف؛ لا تسجيل تلقائي لفروع جديدة
                "keep_unknown_branches": True,
                "lines": [{"branch": l.branch.strip() or "Main",
                           "product": re.sub(r"\s*\[[A-Za-z0-9\-]+\]\s*$", "", l.product.strip()),
                           "quantity": l.quantity, "unit": l.unit.strip()} for l in lines],
            }
            change = order_engine.apply_proposal(cur, customer, profile, proposal, f"manual-{uuid.uuid4().hex[:12]}")
            delivery = order_engine.resolve_delivery_date(payload.delivery_date, profile)
            cur.execute("""UPDATE order_batches SET order_type = %s, po_reference = %s, order_notes = %s,
                               contact_name = %s, contact_phone = %s, location_url = %s, source = 'manual'
                           WHERE customer_id = %s AND delivery_date = %s RETURNING id;""",
                        (otype, payload.po_reference.strip()[:80], payload.notes.strip()[:1000],
                         payload.contact_name.strip()[:150],
                         _digits(payload.contact_phone)[:30] or (customer.get("phone") or "" if otype == "cash" else ""),
                         payload.location_url.strip()[:500], customer["id"], delivery))
            batch_row = cur.fetchone()
            if not change:
                conn.commit()
                return {"status": "unchanged", "customer_id": customer["id"], "batch_id": batch_row and batch_row["id"],
                        "message": "الطلب مطابق لطلب موجود لنفس التاريخ — لم يتغير شيء"}
            actions = order_engine._dispatch_change(cur, customer, change, _current_logistics_target(cur))
            cur.execute("SELECT id FROM order_submissions WHERE batch_id = %s ORDER BY id DESC LIMIT 1;", (change["batch_id"],))
            sub = cur.fetchone()
        conn.commit()
    finally:
        conn.close()
    await dispatch_actions(actions)
    return {"status": "created", "customer_id": customer["id"], "batch_id": change["batch_id"],
            "delivery_date": str(change["delivery_date"]), "ref": f"FD-{sub['id']}" if sub else None,
            "routed_to": "data_entry" if sub else "logistics", "lines": change["after"]}


@app.post("/api/orders/submissions/{sid}/approve")
async def approve_order_submission(sid: int, payload: SubmissionDecisionPayload):
    return await _decide_submission(sid, True, payload)


@app.post("/api/orders/submissions/{sid}/reject")
async def reject_order_submission(sid: int, payload: SubmissionDecisionPayload):
    return await _decide_submission(sid, False, payload)


@app.get("/api/orders/batches")
def list_order_batches(days_back: int = 1):
    """الطلبيات المجمّعة من اليوم فصاعداً (طلبية واحدة لكل عميل وتاريخ تسليم)"""
    conn = get_db_connection()
    if not conn:
        return []
    try:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT b.id, b.delivery_date, b.status, c.company_name, c.brand_name, b.erp_order_no,
                       (SELECT s.status FROM order_submissions s WHERE s.batch_id = b.id ORDER BY s.id DESC LIMIT 1) AS approval_status,
                       COALESCE(json_agg(json_build_object('branch', l.branch_name, 'product', l.product, 'sku', l.product_sku,
                                'quantity', l.quantity, 'unit', l.unit, 'value', l.line_value, 'unit_price', l.unit_price,
                                'price_unit', l.price_unit) ORDER BY l.branch_name, l.product)
                                FILTER (WHERE l.id IS NOT NULL), '[]') AS lines
                FROM order_batches b JOIN customer_accounts c ON c.id = b.customer_id
                LEFT JOIN order_lines l ON l.batch_id = b.id
                WHERE b.delivery_date >= %s
                GROUP BY b.id, c.company_name, c.brand_name
                ORDER BY b.delivery_date ASC, c.company_name ASC LIMIT 200;
            """, (order_engine.today_local() - timedelta(days=max(0, min(days_back, 60))),))
            batches = [dict(r) for r in cur.fetchall()]
            for b in batches:
                b["totals"] = order_engine.lines_totals(cur, b["lines"])
            return batches
    finally:
        conn.close()


@app.get("/api/customers/{customer_id}/order-profile")
def get_order_profile(customer_id: int):
    conn = get_db_connection()
    if not conn:
        raise HTTPException(status_code=500, detail="Database unreachable")
    try:
        with conn.cursor() as cur:
            profile = order_engine.load_profile(cur, customer_id)
            cur.execute("SELECT branch_name FROM customer_branches WHERE customer_id = %s ORDER BY id;", (customer_id,))
            profile["branches"] = [r["branch_name"] for r in cur.fetchall()]
            return profile
    finally:
        conn.close()


@app.post("/api/customers/{customer_id}/order-profile")
def save_order_profile(customer_id: int, payload: OrderProfilePayload):
    data = payload.dict()
    if data.get("reminder_time") and not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", data["reminder_time"]):
        raise HTTPException(status_code=400, detail="وقت التذكير يجب أن يكون بصيغة HH:MM")
    data["reminder_days"] = ",".join(sorted(set(re.findall(r"[0-6]", data.get("reminder_days") or ""))))
    data["lead_days"] = max(0, min(int(data.get("lead_days") or 1), 14))
    data["reminder_frequency"] = "weekly" if data.get("reminder_frequency") == "weekly" else "daily"
    if data.get("products") is None:
        data.pop("products", None)
    else:
        cleaned = []
        for p in data["products"]:
            product = str(p.get("product") or "").strip()
            if not product:
                continue
            # القيمة المختارة من الكتالوج بصيغة "اسم المنتج [الكود]"
            m = re.search(r"\s*\[([A-Za-z0-9\-]+)\]\s*$", product)
            sku = (p.get("sku") or (m.group(1) if m else "")).strip()
            price = p.get("price")
            if price in (None, ""):
                price = None
            else:
                try:
                    price = round(float(price), 3)
                except (TypeError, ValueError):
                    raise HTTPException(status_code=400, detail=f"سعر غير صحيح للمنتج {product}")
                if not (0 <= price < 100000):
                    raise HTTPException(status_code=400, detail=f"سعر غير صحيح للمنتج {product}")
            unit = str(p.get("unit") or "").strip()[:30]
            cleaned.append({"alias": str(p.get("alias") or "").strip()[:120], "product": product[:m.start()].strip() if m else product[:200],
                            "sku": sku[:100], "unit": unit, "notes": str(p.get("notes") or "").strip()[:200],
                            "price": price, "price_unit": (str(p.get("price_unit") or "").strip() or unit)[:30]})
        data["products"] = cleaned[:100]
    if data.get("share_prices_with_bot") is None:
        data.pop("share_prices_with_bot", None)
    conn = get_db_connection()
    if not conn:
        raise HTTPException(status_code=500, detail="Database unreachable")
    try:
        with conn.cursor() as cur:
            if "products" in data:
                # سجل تغيّر الأسعار: كل إضافة أو تعديل أو حذف لسعر منتج يُحفظ بتاريخه
                old = {(x.get("sku") or x.get("product")): x for x in order_engine.load_profile(cur, customer_id).get("products") or []}
                new = {(x.get("sku") or x.get("product")): x for x in data["products"]}
                for key in set(old) | set(new):
                    o, n = old.get(key) or {}, new.get(key) or {}
                    op, np_ = o.get("price"), n.get("price")
                    if (op is None) != (np_ is None) or (op is not None and abs(float(op) - float(np_)) > 0.0005) \
                            or (np_ is not None and (o.get("price_unit") or "") != (n.get("price_unit") or "")):
                        cur.execute("""INSERT INTO customer_price_history (customer_id, product_sku, product, old_price, new_price, price_unit)
                                       VALUES (%s, %s, %s, %s, %s, %s);""",
                                    (customer_id, (n or o).get("sku") or None, (n or o).get("product") or str(key),
                                     op, np_, (n or o).get("price_unit") or ""))
            order_engine.save_profile(cur, customer_id, data)
        conn.commit()
        return {"status": "SUCCESS"}
    finally:
        conn.close()


@app.get("/api/customers/{customer_id}/price-history")
def customer_price_history(customer_id: int):
    conn = get_db_connection()
    if not conn:
        return []
    try:
        with conn.cursor() as cur:
            cur.execute("""SELECT product_sku, product, old_price, new_price, price_unit, changed_at
                           FROM customer_price_history WHERE customer_id = %s ORDER BY changed_at DESC LIMIT 200;""",
                        (customer_id,))
            return cur.fetchall()
    finally:
        conn.close()


_APPROVAL_PAGE = """<!DOCTYPE html><html lang="ar" dir="rtl"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><meta name="robots" content="noindex">
<title>اعتماد طلب</title><style>
body{{font-family:system-ui,Tahoma,sans-serif;background:#f5f0fa;margin:0;padding:16px;color:#222}}
.card{{max-width:440px;margin:24px auto;background:#fff;border-radius:16px;padding:20px;box-shadow:0 4px 18px #3a056a22}}
h1{{font-size:18px;color:#3A056A;margin:0 0 12px}} .muted{{color:#666;font-size:13px}}
table{{width:100%;border-collapse:collapse;margin:12px 0;font-size:14px}} td{{border-bottom:1px solid #eee;padding:6px 4px}}
button{{width:100%;padding:14px;border:0;border-radius:12px;font-size:16px;font-weight:700;margin-top:8px;cursor:pointer}}
.ok{{background:#3A056A;color:#fff}} .no{{background:#fde8e8;color:#b00020}} .done{{padding:12px;border-radius:12px;background:#e8f7ee;color:#106b34;font-weight:700}}
</style></head><body><div class="card">{body}</div></body></html>"""


def _render_approval(pending: dict, company: str, token: str, notice: str = "") -> str:
    from html import escape
    p = pending["proposal"]
    rows = "".join(
        f"<tr><td>{escape(str(l.get('branch','')))}</td><td>{escape(str(l.get('product','')))}</td>"
        f"<td><b>{escape(order_engine._qty(float(l.get('quantity') or 0)))}</b> {escape(str(l.get('unit','')))}</td></tr>"
        for l in (p.get("lines") or []))
    reason = "العميل طلب تأكيد التوفر" if p.get("ambiguity") == "availability" else "البوت غير متأكد وسأل العميل"
    body = (f"<h1>اعتماد طلب — {escape(company)}</h1>"
            f"<div class='muted'>{escape(reason)} · التسليم: {escape(str(p.get('delivery_date') or '-'))} · نوع العملية: {escape(str(p.get('kind')))}</div>"
            f"<table>{rows or '<tr><td>بدون أصناف</td></tr>'}</table>")
    if pending.get("question_text"):
        body += f"<div class='muted'>السؤال للعميل: {escape(pending['question_text'])}</div>"
    if notice or pending["status"] != "pending":
        status_ar = {"approved": "تم اعتماد الطلب ✅", "rejected": "تم رفض الطلب", "expired": "انتهت صلاحية الطلب",
                     "superseded": "استُبدل بطلب أحدث من العميل"}.get(pending["status"], pending["status"])
        who = f" ({escape(pending.get('resolved_by') or '')})" if pending.get("resolved_by") else ""
        body += f"<p class='done'>{escape(notice or status_ar)}{who}</p>"
    else:
        body += (f"<form method='post' action='/approve/{escape(token)}'>"
                 f"<button class='ok' name='action' value='approve'>✅ اعتماد وإرسال للوجستيك</button>"
                 f"<button class='no' name='action' value='reject'>✖ رفض</button></form>")
    return _APPROVAL_PAGE.format(body=body)


def _pending_for_token(token: str) -> tuple:
    pid = order_engine.verify_approval_token(token)
    if not pid:
        raise HTTPException(status_code=404, detail="الرابط غير صالح أو منتهي")
    conn = get_db_connection()
    if not conn:
        raise HTTPException(status_code=500, detail="Database unreachable")
    try:
        with conn.cursor() as cur:
            cur.execute("""SELECT p.*, c.company_name FROM pending_order_confirmations p
                           JOIN customer_accounts c ON c.id = p.customer_id WHERE p.id = %s;""", (pid,))
            row = cur.fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="الطلب غير موجود")
            return dict(row), row["company_name"]
    finally:
        conn.close()


@app.get("/approve/{token}", response_class=HTMLResponse)
def approval_page(token: str):
    """صفحة اعتماد المندوب بضغطة (الرابط موقّع ومؤقت، لا يحتاج تسجيل دخول)"""
    pending, company = _pending_for_token(token)
    return HTMLResponse(_render_approval(pending, company, token))


@app.post("/approve/{token}", response_class=HTMLResponse)
async def approval_submit(token: str, request: Request):
    pending, company = _pending_for_token(token)
    form = await request.form()
    approve = form.get("action") == "approve"
    await _resolve_pending_by_id(pending["id"], approve, "rep-link")
    pending, company = _pending_for_token(token)
    return HTMLResponse(_render_approval(pending, company, token))


# ======================= إعدادات المساعد، قاعدة المعرفة، الشكاوى =======================

@app.get("/api/system/assistant-settings")
def get_assistant_settings():
    conn = get_db_connection()
    if not conn:
        return {"admin_alert_phone": "", "auto_reply_enabled": False}
    try:
        with conn.cursor() as cur:
            return {
                "admin_alert_phone": order_engine.get_setting(cur, "admin_alert_phone"),
                "admin_language": order_engine.admin_language(cur),
                "auto_reply_enabled": order_engine.get_setting(cur, "auto_reply_enabled", "false").lower() == "true",
                "auto_reports_enabled": order_engine.get_setting(cur, "auto_reports_enabled", "true").lower() == "true",
                "ai_enabled": ai_client.is_enabled(),
                "ai_status": ai_client.status_summary(),
                "voice_enabled": bool(os.getenv("TOGETHER_API_KEY", "").strip()),
                "direct_auto_reply_enabled": order_engine.get_setting(
                    cur, direct_chat.SETTING_KEY, "false").lower() == "true",
            }
    finally:
        conn.close()


@app.post("/api/system/assistant-settings")
def save_assistant_settings(payload: AssistantSettingsPayload):
    phone = re.sub(r"[^0-9]", "", payload.admin_alert_phone or "")
    if phone and not (8 <= len(phone) <= 15):
        raise HTTPException(status_code=400, detail="رقم الهاتف غير صحيح (مثال: 96890000000)")
    conn = get_db_connection()
    if not conn:
        raise HTTPException(status_code=500, detail="Database unreachable")
    try:
        with conn.cursor() as cur:
            pairs = [("admin_alert_phone", phone), ("auto_reply_enabled", "true" if payload.auto_reply_enabled else "false"),
                     ("auto_reports_enabled", "true" if payload.auto_reports_enabled else "false")]
            if payload.admin_language:
                pairs.append(("admin_language", i18n.norm(payload.admin_language)))
            if payload.direct_auto_reply_enabled is not None:
                pairs.append((direct_chat.SETTING_KEY, "true" if payload.direct_auto_reply_enabled else "false"))
            for k, v in pairs:
                cur.execute("""INSERT INTO system_config (key_name, key_value) VALUES (%s, %s)
                               ON CONFLICT (key_name) DO UPDATE SET key_value = EXCLUDED.key_value;""", (k, v))
        conn.commit()
        return {"status": "SUCCESS"}
    finally:
        conn.close()


@app.post("/api/system/ai-check")
async def check_ai_connection():
    """اختبار فعلي للاتصال بـ Claude (يكشف المفتاح غير الصالح بدل الاكتفاء بوجوده)"""
    return await ai_client.check_connection()


MAX_KB_UPLOAD = 15 * 1024 * 1024


@app.get("/api/knowledge")
def list_knowledge():
    conn = get_db_connection()
    if not conn:
        return []
    try:
        with conn.cursor() as cur:
            cur.execute("""SELECT id, title, file_name, mime_type, is_active, created_at, updated_at,
                                  LENGTH(content_text) AS char_count, LEFT(content_text, 300) AS preview
                           FROM knowledge_documents ORDER BY id DESC;""")
            return cur.fetchall()
    finally:
        conn.close()


@app.get("/api/knowledge/status")
def knowledge_status():
    """كم من قاعدة المعرفة يراه البوت فعلاً، وأي ملف قُصّ أو استُبعد بسبب الحد"""
    conn = get_db_connection()
    if not conn:
        raise HTTPException(status_code=500, detail="Database unreachable")
    try:
        with conn.cursor() as cur:
            return knowledge.context_report(cur)
    finally:
        conn.close()


@app.get("/api/knowledge/{doc_id}")
def get_knowledge_doc(doc_id: int):
    conn = get_db_connection()
    if not conn:
        raise HTTPException(status_code=500, detail="Database unreachable")
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM knowledge_documents WHERE id = %s;", (doc_id,))
            row = cur.fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="غير موجود")
            return row
    finally:
        conn.close()


def _save_knowledge(title: str, file_name: str, mime: str, text: str) -> dict:
    conn = get_db_connection()
    if not conn:
        raise HTTPException(status_code=500, detail="Database unreachable")
    try:
        with conn.cursor() as cur:
            cur.execute("""INSERT INTO knowledge_documents (title, file_name, mime_type, content_text)
                           VALUES (%s, %s, %s, %s) RETURNING id, LENGTH(content_text) AS char_count;""",
                        (title[:200], file_name[:255], mime[:120], text))
            row = cur.fetchone()
        conn.commit()
        return {"status": "SUCCESS", "id": row["id"], "char_count": row["char_count"]}
    finally:
        conn.close()


@app.post("/api/knowledge/upload")
async def upload_knowledge(file: UploadFile = File(...), title: str = Form("")):
    """رفع ملف معلومات للبوت: PDF، Word، Excel، CSV/نص، أو صورة"""
    raw = await file.read()
    if len(raw) > MAX_KB_UPLOAD:
        raise HTTPException(status_code=400, detail="الحد الأقصى لحجم الملف 15 ميجابايت")
    mime = file.content_type or "application/octet-stream"
    text = await knowledge.extract_document_text(raw, mime, file.filename or "")
    if len(text) < 20:
        raise HTTPException(status_code=400, detail="تعذر استخراج نص من الملف. جرّب PDF نصياً أو Word أو Excel، أو الصق المحتوى كنص.")
    saved = _save_knowledge(title.strip() or (file.filename or "ملف"), file.filename or "", mime, text)
    saved["was_truncated"] = len(text) >= knowledge.MAX_DOC_CHARS
    return saved


@app.post("/api/knowledge/text")
def add_knowledge_text(payload: KnowledgeTextPayload):
    if len(payload.content.strip()) < 5:
        raise HTTPException(status_code=400, detail="المحتوى قصير جداً")
    return _save_knowledge(payload.title.strip() or "ملاحظة", "", "text/plain", payload.content.strip()[:knowledge.MAX_DOC_CHARS])


@app.post("/api/knowledge/{doc_id}/toggle")
def toggle_knowledge(doc_id: int):
    conn = get_db_connection()
    if not conn:
        raise HTTPException(status_code=500, detail="Database unreachable")
    try:
        with conn.cursor() as cur:
            cur.execute("UPDATE knowledge_documents SET is_active = NOT is_active, updated_at = NOW() WHERE id = %s RETURNING is_active;", (doc_id,))
            row = cur.fetchone()
        conn.commit()
        return {"status": "SUCCESS", "is_active": bool(row and row["is_active"])}
    finally:
        conn.close()


@app.delete("/api/knowledge/{doc_id}")
def delete_knowledge(doc_id: int):
    conn = get_db_connection()
    if not conn:
        raise HTTPException(status_code=500, detail="Database unreachable")
    try:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM knowledge_documents WHERE id = %s;", (doc_id,))
        conn.commit()
        return {"status": "SUCCESS"}
    finally:
        conn.close()


@app.get("/api/issues")
def list_issues(status: str = "", issue_type: str = ""):
    conn = get_db_connection()
    if not conn:
        return []
    try:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT i.*, c.company_name FROM customer_issues i JOIN customer_accounts c ON c.id = i.customer_id
                WHERE (%s = '' OR i.status = %s) AND (%s = '' OR i.issue_type = %s)
                ORDER BY i.created_at DESC LIMIT 200;
            """, (status, status, issue_type, issue_type))
            return cur.fetchall()
    finally:
        conn.close()


@app.post("/api/issues/{issue_id}/status")
def update_issue_status(issue_id: int, payload: IssueStatusPayload):
    if payload.status not in ("open", "escalated", "answered_by_bot", "resolved"):
        raise HTTPException(status_code=400, detail="حالة غير صحيحة")
    conn = get_db_connection()
    if not conn:
        raise HTTPException(status_code=500, detail="Database unreachable")
    try:
        with conn.cursor() as cur:
            cur.execute("""UPDATE customer_issues SET status = %s,
                           resolved_at = CASE WHEN %s = 'resolved' THEN NOW() ELSE NULL END WHERE id = %s;""",
                        (payload.status, payload.status, issue_id))
        conn.commit()
        return {"status": "SUCCESS"}
    finally:
        conn.close()


@app.get("/api/issues/summary")
def issues_summary(days: int = 90):
    """ملخص الشكاوى حسب المنتج ونوع المشكلة (لتقارير الجودة والبحث والتطوير)"""
    conn = get_db_connection()
    if not conn:
        return {"by_product": [], "by_category": []}
    try:
        with conn.cursor() as cur:
            since = (" AND created_at > NOW() - (%s || ' days')::interval", (str(max(1, min(days, 365))),))
            cur.execute("SELECT COALESCE(NULLIF(product, ''), 'غير محدد') AS product, COUNT(*) AS n, "
                        "SUM(CASE WHEN severity = 'high' THEN 1 ELSE 0 END) AS high "
                        "FROM customer_issues WHERE issue_type = 'complaint'" + since[0] +
                        " GROUP BY 1 ORDER BY n DESC LIMIT 20;", since[1])
            by_product = cur.fetchall()
            cur.execute("SELECT category, issue_type, COUNT(*) AS n FROM customer_issues WHERE TRUE" + since[0] +
                        " GROUP BY 1, 2 ORDER BY n DESC;", since[1])
            return {"by_product": by_product, "by_category": cur.fetchall()}
    finally:
        conn.close()


# ======================= التقارير الدورية للإدارة =======================

class ReportRequestPayload(BaseModel):
    kind: str
    year: int
    index: Optional[int] = 1


def _report_logo() -> str:
    # الشعار يُحمَّل من الخادم (لا يُضمَّن في كل تقرير محفوظ)
    return "/logo.png"


REPORT_FONTS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fonts")


@app.get("/report-fonts/{name}")
def report_font(name: str):
    """خطوط التقارير حسب الهوية (IBM Plex Sans Arabic، Plus Jakarta Sans، Almarai، Spectral، IBM Plex Mono - رخصة OFL)"""
    if not re.fullmatch(r"(text-(ar|la)-(400|500|600)|disp-ar-(300|400|700|800)|disp-la-(300|400|600)|mono-(400|500))\.woff2", name):
        raise HTTPException(status_code=404)
    return FileResponse(os.path.join(REPORT_FONTS_DIR, name), media_type="font/woff2",
                        headers={"Cache-Control": "public, max-age=31536000, immutable"})


@app.get("/api/reports")
def list_reports():
    conn = get_db_connection()
    if not conn:
        return []
    try:
        with conn.cursor() as cur:
            cur.execute("""SELECT id, period_kind, period_start, period_end, title, source, created_at,
                                  metrics->'narrative'->>'headline' AS headline
                           FROM management_reports ORDER BY period_start DESC, id DESC LIMIT 100;""")
            return cur.fetchall()
    finally:
        conn.close()


@app.post("/api/reports/generate")
async def generate_report(payload: ReportRequestPayload):
    if payload.kind not in ("month", "quarter", "year"):
        raise HTTPException(status_code=400, detail="نوع التقرير غير صحيح")
    try:
        start, end, label = reports.period_bounds(payload.kind, payload.year, payload.index or 1)
    except Exception:
        raise HTTPException(status_code=400, detail="الفترة غير صحيحة")
    if start > order_engine.today_local():
        raise HTTPException(status_code=400, detail="لا يمكن إعداد تقرير لفترة لم تبدأ بعد")
    conn = get_db_connection()
    if not conn:
        raise HTTPException(status_code=500, detail="Database unreachable")
    try:
        rep_ = await reports.generate(conn, payload.kind, start, end, label, "manual", _report_logo())
        return {"status": "SUCCESS", "id": rep_["id"], "title": rep_["title"]}
    finally:
        conn.close()


@app.get("/api/reports/{report_id}/view", response_class=HTMLResponse)
def view_report(report_id: int):
    conn = get_db_connection()
    if not conn:
        raise HTTPException(status_code=500, detail="Database unreachable")
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT html FROM management_reports WHERE id = %s;", (report_id,))
            row = cur.fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="التقرير غير موجود")
            return HTMLResponse(row["html"])
    finally:
        conn.close()


@app.get("/api/reports/{report_id}/excel")
def report_excel(report_id: int):
    conn = get_db_connection()
    if not conn:
        raise HTTPException(status_code=500, detail="Database unreachable")
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT title, metrics, period_start FROM management_reports WHERE id = %s;", (report_id,))
            row = cur.fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="التقرير غير موجود")
    finally:
        conn.close()
    data = reports.metrics_to_xlsx(row["metrics"], row["title"])
    return Response(content=data, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f'attachment; filename="FDC_Report_{row["period_start"]}_{report_id}.xlsx"'})


@app.delete("/api/reports/{report_id}")
def delete_report(report_id: int):
    conn = get_db_connection()
    if not conn:
        raise HTTPException(status_code=500, detail="Database unreachable")
    try:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM management_reports WHERE id = %s;", (report_id,))
        conn.commit()
        return {"status": "SUCCESS"}
    finally:
        conn.close()


async def run_scheduled_reports():
    """
    التقارير التلقائية (بتوقيت مسقط، بعد الساعة 7 صباحاً):
    أول يوم من كل شهر ← تقرير الشهر السابق؛ أول يوم من كل ربع ← تقرير الربع السابق؛ 1 يناير ← التقرير السنوي.
    يُرسل ملخص ورابط التقرير لمسؤول النظام على الواتساب.
    """
    now = order_engine.now_local()
    if now.day != 1 or now.hour < 7:
        return
    due = [("month",)] + ([("quarter",)] if now.month in (1, 4, 7, 10) else []) + ([("year",)] if now.month == 1 else [])
    conn = get_db_connection()
    if not conn:
        return
    try:
        with conn.cursor() as cur:
            if order_engine.get_setting(cur, "auto_reports_enabled", "true").lower() != "true":
                return
            admin = re.sub(r"[^0-9]", "", order_engine.get_setting(cur, "admin_alert_phone"))
            admin_lang = order_engine.admin_language(cur)
        for (kind,) in due:
            start, end, label = reports.last_completed_period(kind, now.date())
            with conn.cursor() as cur:
                cur.execute("SELECT 1 FROM management_reports WHERE period_kind = %s AND period_start = %s AND source = 'auto';",
                            (kind, start))
                exists = cur.fetchone()
            conn.commit()
            if exists:
                continue
            rep_ = await reports.generate(conn, kind, start, end, label, "auto", _report_logo())
            logger.info(f"[Reports] Auto-generated {rep_['title']} (#{rep_['id']})")
            if admin:
                base = order_engine.public_base_url()
                await send_whatsapp_direct(admin, reports.whatsapp_summary(rep_, f"{base}/api/reports/{rep_['id']}/view" if base else "", admin_lang))
    except Exception as e:
        logger.error(f"Scheduled report failed: {e}")
    finally:
        conn.close()


async def retry_failed_ai_messages():
    """إعادة معالجة رسائل العملاء التي تعذّر فهمها أثناء تعطل Claude"""
    conn = get_db_connection()
    if not conn:
        return
    try:
        with conn.cursor() as cur:
            rows = order_engine.due_ai_retries(cur)
            if not rows:
                return
            conf_rows = {}
            cur.execute("SELECT key_name, key_value FROM system_config;")
            conf_rows = {r["key_name"]: r["key_value"] for r in cur.fetchall()}
            logistics_group = resolve_logistics_target(cur, conf_rows)
        conn.commit()
        for row in rows:
            actions = []
            try:
                with conn.cursor() as cur:
                    cur.execute("""SELECT id, company_name, brand_name, phone, assigned_rep_id, language
                                   FROM customer_accounts WHERE id = %s;""", (row["customer_id"],))
                    customer = cur.fetchone()
                conn.commit()
                if not customer:
                    continue
                result = await order_engine.handle_customer_message(conn, dict(customer), IncomingWhatsAppMessage(**row["payload"]),
                                                                    logistics_group)
                ok = not result.get("fallback")
                with conn.cursor() as cur:
                    actions = (result.get("actions") or []) if ok else []
                    actions += order_engine.finish_ai_retry(cur, row, ok, "" if ok else ai_client.LAST_ERROR["message"])
                conn.commit()
                logger.info(f"AI retry #{row['id']} ({row['company_name']}): {'OK' if ok else 'still failing'}")
            except Exception as e:
                conn.rollback()
                logger.error(f"AI retry #{row['id']} error: {e}")
                with conn.cursor() as cur:
                    actions = order_engine.finish_ai_retry(cur, row, False, str(e))
                conn.commit()
            await dispatch_actions(actions)
    finally:
        conn.close()


@app.get("/api/system/ai-test")
async def ai_self_test():
    """زر «اختبار الاتصال بالذكاء الاصطناعي» في الإعدادات"""
    res = await ai_client.self_test()
    conn = get_db_connection()
    if conn:
        try:
            with conn.cursor() as cur:
                cur.execute("""SELECT COUNT(*) FILTER (WHERE status = 'queued') AS queued,
                                      COUNT(*) FILTER (WHERE status = 'failed') AS failed FROM ai_retry_queue;""")
                res.update(dict(cur.fetchone()))
        finally:
            conn.close()
    return res


_wa_unreachable_since = None
_wa_down_since = None
WA_OUTAGE_ALERT_MINUTES = int(os.getenv("WA_OUTAGE_ALERT_MINUTES", "10"))


async def _alert_after_whatsapp_outage(connected: bool):
    """
    انقطاع الواتساب لا يمكن التنبيه عنه عبر الواتساب نفسه، لذلك عند عودة الاتصال بعد انقطاع طويل
    نرسل لمسؤول النظام مدة الانقطاع، لأن رسائل العملاء خلالها قد لا تكون عولجت.
    """
    global _wa_down_since
    now = datetime.utcnow()
    if not connected:
        _wa_down_since = _wa_down_since or now
        return
    if not _wa_down_since:
        return
    started, _wa_down_since = _wa_down_since, None
    minutes = int((now - started).total_seconds() // 60)
    if minutes < WA_OUTAGE_ALERT_MINUTES:
        return
    conn = get_db_connection()
    if not conn:
        return
    try:
        with conn.cursor() as cur:
            admin = re.sub(r"[^0-9]", "", order_engine.get_setting(cur, "admin_alert_phone") or "")
            lang = order_engine.admin_language(cur)
    finally:
        conn.close()
    if not admin:
        return
    offset = timedelta(hours=float(os.getenv("BUSINESS_UTC_OFFSET", "4")))
    frm, to = (started + offset).strftime("%d/%m %H:%M"), (now + offset).strftime("%d/%m %H:%M")
    dur = f"{minutes // 60}h {minutes % 60}m" if minutes >= 60 else f"{minutes}m"
    text = (f"*WhatsApp was disconnected* from {frm} to {to} ({dur}).\n"
            f"Customer messages sent during this time may not have been processed. Please check the groups."
            if lang == "en" else
            f"*انقطع اتصال الواتساب* من {frm} إلى {to} ({dur}).\n"
            f"رسائل العملاء خلال هذه المدة قد لا تكون عولجت. يرجى مراجعة المجموعات.")
    await send_whatsapp_direct(admin, text)


async def supervise_whatsapp_service():
    """
    مراقب خدمة واتساب: الخادم (Python) يبقى يعمل حتى لو توقفت خدمة واتساب (Node) أو تجمّدت،
    فيظهر النظام سليماً بينما لا تصل الطلبات. نعيد تشغيلها إذا خرجت، أو إذا لم تستجب 3 دقائق متتالية.
    """
    global whatsapp_process, _wa_unreachable_since
    if not os.path.exists("whatsapp_service.js") or os.getenv("WA_SUPERVISOR", "on") == "off":
        return
    if whatsapp_process is None or whatsapp_process.poll() is not None:
        code = None if whatsapp_process is None else whatsapp_process.returncode
        logger.error(f"WhatsApp service is not running (exit code {code}). Restarting it.")
        _wa_unreachable_since = None
        start_whatsapp_service()
        return
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            status = (await client.get("http://127.0.0.1:3001/qr-status")).json()
        _wa_unreachable_since = None
        await _alert_after_whatsapp_outage(bool(status.get("connected")))
    except Exception:
        now = time.time()
        _wa_unreachable_since = _wa_unreachable_since or now
        if now - _wa_unreachable_since >= 180:
            logger.error("WhatsApp service not responding for 3 minutes. Restarting it.")
            try:
                whatsapp_process.kill()
                whatsapp_process.wait(timeout=10)
            except Exception:
                pass
            _wa_unreachable_since = None
            start_whatsapp_service()


async def order_scheduler_loop():
    """كل دقيقة: إرسال تذكيرات الطلب المستحقة وإنهاء طلبات التأكيد القديمة"""
    await asyncio.sleep(20)
    while True:
        try:
            await supervise_whatsapp_service()
        except Exception as e:
            logger.error(f"WhatsApp supervisor error: {e}")
        try:
            conn = get_db_connection()
            if conn:
                try:
                    with conn.cursor() as cur:
                        order_engine.expire_old_pending(cur)
                        actions = order_engine.due_reminders(cur)
                        # ملخص الطلبات المعتمدة للوجستيك في المواعيد المحددة
                        if order_engine.data_entry_target(cur) and order_engine.logistics_mode(cur) == "digest" \
                                and order_engine.digest_due(cur):
                            actions += order_approval.send_digest(cur, _current_logistics_target(cur))
                    conn.commit()
                finally:
                    conn.close()
                await dispatch_actions(actions)
                await retry_failed_ai_messages()
                await mailer.flush(get_db_connection)
            await run_scheduled_reports()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error(f"Order scheduler error: {e}")
        await asyncio.sleep(60)


@app.post("/api/whatsapp/webhook")
async def handle_whatsapp_webhook(msg: IncomingWhatsAppMessage):
    chat_id = msg.chat_id.strip()
    if "@newsletter" in chat_id or "status@broadcast" in chat_id:
        return {"status": "IGNORED_BROADCAST"}

    conn = get_db_connection()
    if not conn:
        return {"status": "ERROR"}

    try:
        with conn.cursor() as cur:
            fresh = order_engine.first_delivery(cur, chat_id, msg.message_id or "", msg.event_type, msg.message_text or "")
        conn.commit()
        if not fresh:
            logger.info(f"Duplicate WhatsApp delivery ignored: {chat_id} {msg.message_id}")
            return {"status": "DUPLICATE_IGNORED", "actions": []}
        text = msg.message_text.strip()
        channel_name = "محادثة مباشرة"
        reply_text = None
        forward_to_logistics = None
        logistics_text = None
        clean_phone = msg.sender_phone.replace("+", "").strip()
        send_catalog = False

        # استبعاد فوري لأي رسالة قادمة من فريق العمل الداخلي
        with conn.cursor() as cur:
            cur.execute("""
                SELECT id, name FROM sales_executives 
                WHERE regexp_replace(phone_number, '[^0-9]', '', 'g') LIKE %s 
                   OR %s LIKE concat('%%', regexp_replace(phone_number, '[^0-9]', '', 'g'), '%%')
                LIMIT 1;
            """, (f"%{clean_phone[-8:]}%", clean_phone))
            is_staff = cur.fetchone()
            # رسائل الفريق لا تُعامل كطلبات، لكنها تُحفظ كسياق للمحرك الذكي (مثل سؤال المندوب "بدنا اوردر صلالة")
            sender_is_staff = bool(is_staff) or "FDC" in (msg.sender_name or "").upper() \
                or msg.is_from_me or msg.sender_is_staff_hint

        with conn.cursor() as cur:
            cur.execute("SELECT key_name, key_value FROM system_config;")
            conf = {r["key_name"]: r["key_value"] for r in cur.fetchall()}
            logistics_group = resolve_logistics_target(cur, conf)
            auto_welcome_enabled = conf.get("exhibition_auto_reply_enabled") == "true"
            welcome_greeting = conf.get("exhibition_greeting_text", "")

            # ---------- ردود موظف إدخال البيانات (رقم الطلب / اعتماد المالية) ----------
            entry_target = (conf.get("data_entry_target") or "").strip()
            if entry_target and msg.event_type == "NORMAL" and not msg.is_from_me \
                    and order_approval.is_data_entry_chat(entry_target, chat_id, clean_phone):
                conn.commit()
                return order_approval.handle_data_entry_message(conn, msg, logistics_group)

            # ---------- وضع المعرض: الرد على المحادثات الخاصة (ترحيب + ملف + ردود ذكية من قاعدة المعرفة) ----------
            if auto_welcome_enabled and not chat_id.endswith("@g.us") and msg.event_type == "NORMAL":
                internal_numbers = {re.sub(r"[^0-9]", "", conf.get(k) or "")[-8:]
                                    for k in ("admin_alert_phone", "logistics_group_id", "data_entry_target")} - {""}
                known_staff = bool(is_staff) or "FDC" in (msg.sender_name or "").upper()
                # ردود الفريق اليدوية من رقم البوت نفسه (is_from_me) تُمرَّر دائماً ليتوقف الرد الآلي في المحادثة
                if msg.is_from_me or (not known_staff and clean_phone[-8:] not in internal_numbers):
                    conn.commit()
                    file_info = exhibition_file_info()
                    return await visitor_chat.handle_visitor_message(conn, msg, conf, file_info)

            pure_group_num = re.sub(r'[^0-9]', '', chat_id)
            customer = None

            if pure_group_num:
                cur.execute("""
                SELECT id, company_name, brand_name, phone, assigned_rep_id, language
                FROM customer_accounts 
                WHERE regexp_replace(whatsapp_group_id, '[^0-9]', '', 'g') = %s 
                   OR whatsapp_group_id ILIKE %s 
                LIMIT 1;
                """, (pure_group_num, f"%{pure_group_num}%"))
                customer = cur.fetchone()

            # ---------- المحرك الذكي لفهم الطلبات (Claude) ----------
            # مجموعات العملاء تمر دائماً بالمحرك الذكي (ومنه لإدخال البيانات). عند تعطل Claude تُحفظ الرسالة
            # لإعادة المحاولة ويُنبَّه مسؤول النظام، ولا يُستخدم المحلل القديم الذي يرسل للوجستيك مباشرة.
            if customer and chat_id.endswith("@g.us") and msg.event_type in ("NORMAL", "MESSAGE_EDITED", "MESSAGE_DELETED"):
                conn.commit()
                if sender_is_staff:
                    return order_engine.handle_staff_message(conn, dict(customer), msg, logistics_group)
                result = await order_engine.handle_customer_message(conn, dict(customer), msg, logistics_group)
                if not result.get("fallback"):
                    try:
                        with conn.cursor() as log_cur:
                            log_cur.execute("""
                            INSERT INTO whatsapp_logs (created_at, sender_name, sender_phone, channel_name, is_external_call, message_body)
                            VALUES (NOW(), %s, %s, %s, FALSE, %s);
                            """, (msg.sender_name, clean_phone, f"مجموعة: {customer['company_name']}",
                                  text or ("[صورة/ملف]" if msg.media_base64 else "")))
                        conn.commit()
                    except Exception:
                        conn.rollback()
                    return result
                logger.warning("Smart order engine unavailable -> queued for retry.")
                with conn.cursor() as q_cur:
                    actions = order_engine.queue_ai_retry(q_cur, dict(customer), msg.dict(), ai_client.LAST_ERROR["message"])
                conn.commit()
                return {"status": "SMART_QUEUED_FOR_RETRY", "actions": actions}

            # ---------- الرد الآلي على المحادثات المباشرة من أي رقم (من قاعدة المعرفة) ----------
            admin_phone = re.sub(r"[^0-9]", "", order_engine.get_setting(cur, "admin_alert_phone") or "")
            # أرقام داخلية (مسؤول النظام، اللوجستيات، إدخال البيانات) لا يرد عليها البوت آلياً
            internal_numbers = [n for n in (admin_phone,
                                            re.sub(r"[^0-9]", "", "" if "@g.us" in (logistics_group or "") else (logistics_group or "")),
                                            re.sub(r"[^0-9]", "", "" if "@g.us" in entry_target else entry_target))
                                if len(n) >= 8]
            is_admin_chat = bool(clean_phone) and any(clean_phone.endswith(n[-8:]) for n in internal_numbers)
            if (direct_chat.is_direct_chat(chat_id) and not customer and msg.event_type == "NORMAL"
                    and conf.get(direct_chat.SETTING_KEY) == "true" and ai_client.is_enabled()
                    and not is_admin_chat and (msg.is_from_me or not sender_is_staff)):
                admin_lang = order_engine.admin_language(cur)
                conn.commit()
                result = await direct_chat.handle(
                    conn, msg, conf, clean_phone, os.path.exists(CATALOG_FILE_PATH),
                    knowledge.build_context, knowledge.answer_direct, admin_phone, admin_lang)
                if result.get("send_catalog"):
                    result["catalog_path"] = CATALOG_FILE_PATH
                return result

            if sender_is_staff:
                logger.info(f"Ignored message from internal sales representative: {msg.sender_name} ({clean_phone})")
                return {"status": "IGNORED_INTERNAL_STAFF"}
            if not text and not msg.shared_location_url and msg.event_type != 'MESSAGE_DELETED':
                return {"status": "IGNORED_EMPTY"}

            if msg.event_type == 'MESSAGE_DELETED':
                # الطلبية المحذوفة من الواتساب تُلغى من الإحصائيات ويُبلَّغ فريق اللوجستيك.
                # يُقرأ الطلب من قاعدة البيانات (وليس من الذاكرة) حتى يعمل الإلغاء بعد إعادة تشغيل الخادم.
                cached_order = dispatched_messages_cache.pop(msg.message_id, None) if msg.message_id else None
                if msg.message_id:
                    cur.execute("""
                        DELETE FROM dispatched_orders WHERE message_id = %s
                        RETURNING customer_name, branch_name;
                    """, (msg.message_id,))
                    deleted_rows = cur.fetchall()
                    if deleted_rows:
                        cached_order = {"company": deleted_rows[0]["customer_name"], "branch": deleted_rows[0]["branch_name"]}
                    conn.commit()
                if cached_order:
                    if logistics_group:
                        cancel_notice = (
                            f"🚫 *ORDER RETRACTED / CANCELLED BY SENDER*\n"
                            f"----------------------------------------\n"
                            f"*Company:* {cached_order.get('company')}\n"
                            f"*Branch:* {cached_order.get('branch')}\n"
                            f"----------------------------------------\n"
                            f"⚠️ *Notice:* The customer deleted the order message from WhatsApp. Please hold and do not dispatch."
                        )
                        forward_to_logistics = logistics_group
                        logistics_text = cancel_notice
                return {
                    "status": "PROCESSED_DELETE",
                    "forward_to_logistics": forward_to_logistics,
                    "logistics_text": logistics_text
                }

            if customer:
                channel_name = f"مجموعة: {customer['company_name']} ({customer['brand_name'] or 'عام'})"
                
                kw_val = conf.get("order_trigger_keywords", "")
                if kw_val:
                    trigger_keywords = [k.strip().lower() for k in kw_val.split(",") if k.strip()]
                else:
                    trigger_keywords = [
                        "box", "boxes", "cartoon", "carton", "cartons", "ctn", "odare", "order", "orders",
                        "potato", "buns", "bun", "bread", "brioche", "طلب", "طلبية", "طلبيات", "كرتون", 
                        "كراتين", "كرتونين", "حبة", "حبات", "اوردر", "أوردر", "صلالة", "مسقط"
                    ]
                
                if any(k in text.lower() for k in trigger_keywords) or bool(msg.shared_location_url):
                    is_actual_order = await classify_order_intent(text)

                    if is_actual_order:
                        cur.execute("SELECT * FROM customer_branches WHERE customer_id = %s;", (customer["id"],))
                        branches = cur.fetchall()
                        
                        logistics_msg, matched_branch_name, parsed_order_date, order_items, branch_identified = await format_dispatch_order_en(
                            text, customer, msg.sender_phone, msg.sender_name, branches, msg.shared_location_url or ""
                        )

                        # إذا كان الفرع غير محدد أو فرعاً جديداً تماماً دون موقع، يُرسل استفسار التحديد التفاعلي
                        if not branch_identified:
                            reply_text = (
                                "فضلاً، يرجى تحديد الفرع المطلوب للتوصيل (مثلاً: فرع الخوض، فرع بوشر) أو مشاركة موقع الفرع (Location) لتأكيد أمر التوريد لفريق اللوجستيك.\n\n"
                                "Kindly specify the target delivery branch (e.g., Al Khoudh Branch, Boshar Branch) or share the branch Location Pin to confirm the dispatch order for the logistics team."
                            )
                            logger.info(f"Ambiguous branch for customer {customer['id']}. Sent interactive bilingual query in group.")
                        else:
                            if msg.event_type == 'MESSAGE_EDITED':
                                logistics_msg = (
                                    f"✏️ *AMENDED ORDER (CUSTOMER UPDATED MESSAGE)*\n"
                                    f"----------------------------------------\n"
                                    f"{logistics_msg.split('----------------------------------------', 1)[-1]}"
                                )

                            if logistics_group:
                                forward_to_logistics = logistics_group
                                logistics_text = logistics_msg

                            if msg.message_id:
                                dispatched_messages_cache[msg.message_id] = {
                                    "company": customer["company_name"],
                                    "branch": matched_branch_name,
                                    "time": datetime.now().isoformat()
                                }

                            save_dispatched_order_items(
                                customer["id"], customer["company_name"], matched_branch_name, parsed_order_date, order_items, message_id=msg.message_id
                            )
                    else:
                        logger.info(f"Classified as DISCUSSION. Withheld from logistics: {text[:45]}")

            else:
                if auto_welcome_enabled and direct_chat.is_direct_chat(chat_id) and not is_admin_chat \
                        and direct_chat.welcome_once(cur, chat_id, text, welcome_greeting):
                    reply_text = welcome_greeting
                    send_catalog = os.path.exists(CATALOG_FILE_PATH)

            try:
                cur.execute("""
                INSERT INTO whatsapp_logs (created_at, sender_name, sender_phone, channel_name, is_external_call, message_body)
                VALUES (NOW(), %s, %s, %s, FALSE, %s);
                """, (msg.sender_name, clean_phone, channel_name, text))
            except Exception:
                pass

            conn.commit()
            return {
                "status": "PROCESSED",
                "reply_text": reply_text,
                "send_catalog": send_catalog,
                "catalog_path": CATALOG_FILE_PATH if send_catalog else None,
                "forward_to_logistics": forward_to_logistics,
                "logistics_text": logistics_text
            }
    finally:
        conn.close()

# ----------------- مسارات إحصائيات الطلبيات الشهرية -----------------
@app.get("/api/analytics/monthly-orders")
def get_monthly_orders_analytics(month: Optional[str] = None, customer_id: Optional[int] = None):
    conn = get_db_connection()
    if not conn:
        return {"records": [], "totals_by_item": [], "total_boxes": 0}
    try:
        with conn.cursor() as cur:
            query = """
                SELECT 
                    TO_CHAR(order_date, 'YYYY-MM') AS order_month,
                    customer_name,
                    branch_name,
                    item_name,
                    SUM(quantity) AS total_qty,
                    unit
                FROM dispatched_orders
                WHERE 1=1
            """
            params = []
            if month:
                query += " AND TO_CHAR(order_date, 'YYYY-MM') = %s"
                params.append(month)
            if customer_id:
                query += " AND customer_id = %s"
                params.append(customer_id)

            query += " GROUP BY order_month, customer_name, branch_name, item_name, unit ORDER BY order_month DESC, customer_name ASC;"
            cur.execute(query, tuple(params))
            rows = cur.fetchall()

            total_boxes = sum(r["total_qty"] for r in rows)

            item_query = """
                SELECT item_name, SUM(quantity) as item_total 
                FROM dispatched_orders 
                WHERE 1=1
            """
            item_params = []
            if month:
                item_query += " AND TO_CHAR(order_date, 'YYYY-MM') = %s"
                item_params.append(month)
            if customer_id:
                item_query += " AND customer_id = %s"
                item_params.append(customer_id)
            item_query += " GROUP BY item_name ORDER BY item_total DESC;"

            cur.execute(item_query, tuple(item_params))
            item_totals = cur.fetchall()

            return {
                "records": rows,
                "totals_by_item": item_totals,
                "total_boxes": total_boxes
            }
    finally:
        conn.close()

# ----------------- مسارات العملاء وفروعهم -----------------
@app.get("/api/customers")
def get_customers():
    conn = get_db_connection()
    if not conn:
        return []
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM customer_accounts ORDER BY id ASC;")
            return cur.fetchall()
    finally:
        conn.close()

def _customer_lang(value: Optional[str]) -> str:
    """auto = البوت يرد بنفس لغة رسالة العميل"""
    return value if value in i18n.LANGS else "auto"


@app.post("/api/customers")
def create_customer(payload: CreateCustomerPayload):
    conn = get_db_connection()
    if not conn:
        raise HTTPException(status_code=500, detail="Database unreachable")
    try:
        with conn.cursor() as cur:
            cur.execute("""
            INSERT INTO customer_accounts (company_name, brand_name, sector, region, contact_person, phone, assigned_rep_id, assigned_rep_name, whatsapp_group_id, status)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 'نشط') RETURNING id;
            """, (
                payload.company_name.strip(), payload.brand_name.strip() if payload.brand_name else "",
                payload.sector or "مطاعم", payload.region or "مسقط",
                (payload.contact_person or "").strip(), payload.phone.strip(),
                payload.assigned_rep_id, payload.assigned_rep_name or "",
                payload.whatsapp_group_id.strip() if payload.whatsapp_group_id else ""
            ))
            new_id = cur.fetchone()["id"]
            cur.execute("UPDATE customer_accounts SET language = %s WHERE id = %s;", (_customer_lang(payload.language), new_id))
            conn.commit()
            return {"status": "SUCCESS", "id": new_id}
    finally:
        conn.close()

@app.post("/api/customers/{cust_id}/update")
def update_customer(cust_id: int, payload: UpdateCustomerPayload):
    conn = get_db_connection()
    if not conn:
        raise HTTPException(status_code=500, detail="Database unreachable")
    try:
        with conn.cursor() as cur:
            cur.execute("""
            UPDATE customer_accounts
            SET company_name = %s, brand_name = %s, region = %s, phone = %s, 
                assigned_rep_id = %s, assigned_rep_name = %s, whatsapp_group_id = %s
            WHERE id = %s;
            """, (
                payload.company_name.strip(), payload.brand_name.strip() if payload.brand_name else "",
                payload.region or "مسقط", payload.phone.strip(),
                payload.assigned_rep_id, payload.assigned_rep_name or "",
                payload.whatsapp_group_id.strip() if payload.whatsapp_group_id else "",
                cust_id
            ))
            cur.execute("UPDATE customer_accounts SET language = %s WHERE id = %s;", (_customer_lang(payload.language), cust_id))
            conn.commit()
            return {"status": "SUCCESS"}
    finally:
        conn.close()

@app.delete("/api/customers/{cust_id}")
def delete_customer(cust_id: int):
    conn = get_db_connection()
    if not conn:
        raise HTTPException(status_code=500, detail="Database error")
    try:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM customer_accounts WHERE id = %s;", (cust_id,))
            conn.commit()
            return {"status": "SUCCESS"}
    finally:
        conn.close()

@app.get("/api/customers/{customer_id}/branches")
def get_customer_branches(customer_id: int):
    conn = get_db_connection()
    if not conn:
        return []
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM customer_branches WHERE customer_id = %s ORDER BY id ASC;", (customer_id,))
            return cur.fetchall()
    finally:
        conn.close()

@app.post("/api/customers/branches")
def add_customer_branch(payload: CustomerBranchPayload):
    conn = get_db_connection()
    if not conn:
        raise HTTPException(status_code=500, detail="Database not reachable")
    try:
        with conn.cursor() as cur:
            cur.execute("""
            INSERT INTO customer_branches (customer_id, branch_name, branch_phone, location_url, city, aliases)
            VALUES (%s, %s, %s, %s, %s, %s) RETURNING id;
            """, (payload.customer_id, payload.branch_name.strip(), payload.branch_phone or "", payload.location_url or "",
                  payload.city or "مسقط", branch_import.join_aliases(branch_import.split_aliases(payload.aliases))))
            new_id = cur.fetchone()["id"]
            conn.commit()
            return {"status": "SUCCESS", "id": new_id}
    finally:
        conn.close()

@app.post("/api/customers/branches/{branch_id}/update")
def update_customer_branch(branch_id: int, payload: UpdateCustomerBranchPayload):
    conn = get_db_connection()
    if not conn:
        raise HTTPException(status_code=500, detail="Database not reachable")
    try:
        with conn.cursor() as cur:
            cur.execute("""
            UPDATE customer_branches 
            SET branch_name = %s, branch_phone = %s, location_url = %s, city = %s
            WHERE id = %s;
            """, (payload.branch_name.strip(), payload.branch_phone or "", payload.location_url or "", payload.city or "مسقط", branch_id))
            if payload.aliases is not None:
                cur.execute("UPDATE customer_branches SET aliases = %s WHERE id = %s;",
                            (branch_import.join_aliases(branch_import.split_aliases(payload.aliases)), branch_id))
            conn.commit()
            return {"status": "SUCCESS"}
    finally:
        conn.close()

@app.delete("/api/customers/branches/{branch_id}")
def delete_customer_branch(branch_id: int):
    conn = get_db_connection()
    if not conn:
        raise HTTPException(status_code=500, detail="Database not reachable")
    try:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM customer_branches WHERE id = %s;", (branch_id,))
            conn.commit()
            return {"status": "SUCCESS"}
    finally:
        conn.close()

# ----------------- استيراد الفروع دفعة واحدة (Excel) -----------------
def _customer_and_branches(cur, customer_id: int):
    cur.execute("SELECT id, company_name FROM customer_accounts WHERE id = %s;", (customer_id,))
    customer = cur.fetchone()
    if not customer:
        raise HTTPException(status_code=404, detail="العميل غير موجود")
    cur.execute("SELECT * FROM customer_branches WHERE customer_id = %s ORDER BY id ASC;", (customer_id,))
    return customer, [dict(r) for r in cur.fetchall()]


async def _read_branch_file(file: UploadFile) -> list:
    raw = await file.read()
    if len(raw) > 5 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="الحد الأقصى لحجم الملف 5 ميجابايت")
    try:
        return branch_import.read_rows(raw)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.get("/api/customers/{customer_id}/branches/template")
def download_branches_template(customer_id: int):
    """قالب Excel معبأ مسبقاً بفروع العميل الحالية"""
    conn = get_db_connection()
    if not conn:
        raise HTTPException(status_code=500, detail="Database unreachable")
    try:
        with conn.cursor() as cur:
            customer, branches = _customer_and_branches(cur, customer_id)
    finally:
        conn.close()
    data = branch_import.build_template(customer["company_name"] or "", branches)
    safe = re.sub(r"[^A-Za-z0-9_-]+", "_", customer["company_name"] or "").strip("_") or f"customer_{customer_id}"
    return Response(content=data, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f'attachment; filename="FDC_Branches_{safe}.xlsx"'})


@app.post("/api/customers/{customer_id}/branches/import/preview")
async def preview_branches_import(customer_id: int, file: UploadFile = File(...)):
    """معاينة الملف قبل الحفظ: جديد / محدّث / بدون تغيير / أخطاء (لا يُحفظ شيء هنا)"""
    rows = await _read_branch_file(file)
    conn = get_db_connection()
    if not conn:
        raise HTTPException(status_code=500, detail="Database unreachable")
    try:
        with conn.cursor() as cur:
            _, branches = _customer_and_branches(cur, customer_id)
    finally:
        conn.close()
    return branch_import.build_preview(rows, branches)


@app.post("/api/customers/{customer_id}/branches/import/apply")
async def apply_branches_import(customer_id: int, file: UploadFile = File(...)):
    """حفظ الفروع الجديدة والمحدّثة من الملف نفسه؛ صفوف الأخطاء تُتجاهل ولا يُحذف أي فرع"""
    rows = await _read_branch_file(file)
    conn = get_db_connection()
    if not conn:
        raise HTTPException(status_code=500, detail="Database unreachable")
    try:
        with conn.cursor() as cur:
            _, branches = _customer_and_branches(cur, customer_id)
            # المعاينة تُعاد على البيانات الحالية لحظة الحفظ حتى لا نعتمد على معاينة قديمة
            preview = branch_import.build_preview(rows, branches)
            result = branch_import.apply_preview(cur, customer_id, preview)
        conn.commit()
    except HTTPException:
        raise
    except Exception as e:
        conn.rollback()
        logger.error(f"Branch import failed for customer {customer_id}: {e}")
        raise HTTPException(status_code=500, detail="تعذر حفظ الفروع، لم يُحفظ أي تغيير")
    finally:
        conn.close()
    return {"status": "SUCCESS", **result, "summary": preview["summary"]}

# ----------------- مسارات الأهداف والفرص -----------------
@app.get("/api/targets")
def get_targets():
    conn = get_db_connection()
    if not conn:
        return []
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM sales_targets ORDER BY status DESC, id DESC;")
            rows = cur.fetchall()
            for r in rows:
                r["target_value"] = float(r.get("target_value") or 0)
            return rows
    finally:
        conn.close()

@app.post("/api/targets")
def create_target(payload: CreateTargetPayload):
    conn = get_db_connection()
    if not conn:
        raise HTTPException(status_code=500, detail="Database error")
    try:
        with conn.cursor() as cur:
            cur.execute("""
            INSERT INTO sales_targets (title, customer_id, customer_name, rep_id, rep_name, target_value, pipeline_stage, status)
            VALUES (%s, %s, %s, %s, %s, %s, %s, 'IN_PROGRESS') RETURNING id;
            """, (
                payload.title.strip(), payload.customer_id, payload.customer_name,
                payload.rep_id, payload.rep_name, payload.target_value or 0.0,
                payload.pipeline_stage or "LEAD_CONTACT"
            ))
            new_id = cur.fetchone()["id"]
            conn.commit()
            return {"status": "SUCCESS", "id": new_id}
    finally:
        conn.close()

@app.post("/api/targets/{target_id}/update")
def update_sales_target(target_id: int, payload: UpdateTargetPayload):
    conn = get_db_connection()
    if not conn:
        raise HTTPException(status_code=500, detail="Database error")
    try:
        with conn.cursor() as cur:
            cur.execute("""
            UPDATE sales_targets
            SET title = %s, customer_name = %s, rep_name = %s, target_value = %s, pipeline_stage = %s
            WHERE id = %s;
            """, (
                payload.title.strip(), payload.customer_name, payload.rep_name,
                payload.target_value or 0.0, payload.pipeline_stage, target_id
            ))
            conn.commit()
            return {"status": "SUCCESS"}
    finally:
        conn.close()

@app.delete("/api/targets/{target_id}")
def delete_target(target_id: int):
    conn = get_db_connection()
    if not conn:
        raise HTTPException(status_code=500, detail="Database error")
    try:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM sales_targets WHERE id = %s;", (target_id,))
            conn.commit()
            return {"status": "SUCCESS"}
    finally:
        conn.close()

# ----------------- مسارات الوكلاء الموحدين -----------------
@app.get("/api/agents")
def get_unified_agents():
    conn = get_db_connection()
    if not conn:
        return []
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM ai_agents ORDER BY id ASC;")
            return cur.fetchall()
    finally:
        conn.close()

@app.post("/api/agents")
def create_unified_agent(payload: UnifiedAgentPayload):
    conn = get_db_connection()
    if not conn:
        raise HTTPException(status_code=500, detail="Database not reachable")
    try:
        with conn.cursor() as cur:
            cur.execute("""
            INSERT INTO ai_agents (name, listen_scope, dispatch_channel, system_prompt, is_active)
            VALUES (%s, %s, %s, %s, TRUE) RETURNING id;
            """, (payload.name.strip(), payload.listen_scope or "ALL_GROUPS", payload.dispatch_channel or "", payload.system_prompt.strip()))
            new_id = cur.fetchone()["id"]
            conn.commit()
            return {"status": "SUCCESS", "id": new_id}
    finally:
        conn.close()

@app.post("/api/agents/{agent_id}/update")
def update_agent(agent_id: int, payload: UpdateAgentPayload):
    conn = get_db_connection()
    if not conn:
        raise HTTPException(status_code=500, detail="Database error")
    try:
        with conn.cursor() as cur:
            cur.execute("""
            UPDATE ai_agents
            SET name = %s, listen_scope = %s, dispatch_channel = %s, system_prompt = %s
            WHERE id = %s;
            """, (
                payload.name.strip(), payload.listen_scope or "ALL_GROUPS",
                payload.dispatch_channel.strip() if payload.dispatch_channel else "",
                payload.system_prompt.strip(), agent_id
            ))
            conn.commit()
            return {"status": "SUCCESS"}
    finally:
        conn.close()

@app.delete("/api/agents/{agent_id}")
def delete_unified_agent(agent_id: int):
    conn = get_db_connection()
    if not conn:
        raise HTTPException(status_code=500, detail="Database error")
    try:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM ai_agents WHERE id = %s;", (agent_id,))
            conn.commit()
            return {"status": "SUCCESS"}
    finally:
        conn.close()

@app.post("/api/agents/test-global")
async def test_unified_agent(payload: dict):
    agent_id = payload.get("agent_id")
    test_target = payload.get("test_phone", "").strip()
    conn = get_db_connection()
    if not conn:
        raise HTTPException(status_code=500, detail="قاعدة البيانات غير متصلة")

    try:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM ai_agents WHERE id = %s;", (agent_id,))
            agent = cur.fetchone()
            if not agent:
                raise HTTPException(status_code=404, detail="الوكيل غير موجود")

            destination = agent.get("dispatch_channel") or test_target
            if not destination:
                raise HTTPException(status_code=400, detail="يرجى إدخال رقم هاتف الاختبار")

            message_text = (
                f"*DISPATCH & DELIVERY ORDER (TEST SIMULATION)*\n"
                f"----------------------------------------\n"
                f"*Company:* Yummies Burgers & Bakery\n"
                f"*Brand:* Yummies\n"
                f"*Branch:* Boshar Branch\n"
                f"*Order Received Date:* {datetime.now().strftime('%d/%m/%Y')}\n"
                f"*Target Delivery Date:* ASAP (Subject to Logistics Schedule)\n"
                f"----------------------------------------\n"
                f"*Ordered Items & Quantities:*\n"
                f"- Brioche Burger Bun 75g: 10 Cartons\n"
                f"- Potato Roll Bread 65g: 8 Cartons\n"
                f"----------------------------------------\n"
                f"*Branch Contact:* +96894987936\n"
                f"*Delivery Location:*\n"
                f"https://maps.google.com/?q=23.5880,58.3829\n"
                f"----------------------------------------\n"
                f"Food Development Co. | Logistics & Operations"
            )

        sent = await send_whatsapp_direct(destination, message_text)
        if sent:
            return {"status": "SUCCESS", "to": destination, "message_preview": message_text}
        else:
            raise HTTPException(status_code=400, detail="فشل الإرسال عبر محرك الواتساب")
    finally:
        conn.close()

# ----------------- مسارات فريق المبيعات -----------------
@app.get("/api/reps")
def get_reps():
    conn = get_db_connection()
    if not conn:
        return []
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM sales_executives ORDER BY id ASC;")
            reps = cur.fetchall()
            enriched = []
            for r in reps:
                enriched.append({
                    "id": r["id"], "name": r["name"], "employee_code": r["employee_code"],
                    "phone_number": r["phone_number"], "region": r["region"],
                    "monthly_target": float(r.get("monthly_target") or 0),
                    "achieved_sales": float(r.get("achieved_sales") or 0),
                    "total_expenses": float(r.get("total_expenses") or 0),
                    "status": r["status"] or "نشط",
                    "language": i18n.norm(r.get("language")),
                })
            return enriched
    finally:
        conn.close()

@app.post("/api/reps")
def create_sales_rep(payload: UpdateRepPayload):
    """إضافة عضو لفريق المبيعات (رقمه يستقبل تنبيهات عملائه بلغته المختارة)"""
    name, phone = payload.name.strip(), re.sub(r"[^0-9]", "", payload.phone_number or "")
    if not name or not (8 <= len(phone) <= 15):
        raise HTTPException(status_code=400, detail="أدخل الاسم ورقم هاتف صحيحاً (مثال: 96890000000)")
    conn = get_db_connection()
    if not conn:
        raise HTTPException(status_code=500, detail="Database error")
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT 1 FROM sales_executives WHERE regexp_replace(phone_number, '[^0-9]', '', 'g') = %s;", (phone,))
            if cur.fetchone():
                raise HTTPException(status_code=400, detail="هذا الرقم مسجل لعضو آخر")
            cur.execute("SELECT COALESCE(MAX(id), 0) + 1 AS n FROM sales_executives;")
            code = f"REP-{cur.fetchone()['n']:03d}"
            cur.execute("""
                INSERT INTO sales_executives (name, employee_code, phone_number, region, monthly_target, status, language)
                VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING id;
            """, (name, code, phone, (payload.region or "").strip() or "-", payload.monthly_target or 0.0,
                  payload.status or "نشط", i18n.norm(payload.language)))
            new_id = cur.fetchone()["id"]
        conn.commit()
        return {"status": "SUCCESS", "id": new_id, "employee_code": code}
    finally:
        conn.close()


@app.post("/api/reps/{rep_id}/update")
def update_sales_rep(rep_id: int, payload: UpdateRepPayload):
    conn = get_db_connection()
    if not conn:
        raise HTTPException(status_code=500, detail="Database error")
    try:
        with conn.cursor() as cur:
            cur.execute("""
            UPDATE sales_executives 
            SET name = %s, region = %s, phone_number = %s, monthly_target = %s, status = %s, language = %s
            WHERE id = %s;
            """, (
                payload.name.strip(), payload.region.strip(), 
                payload.phone_number.strip(), payload.monthly_target or 0.0, 
                payload.status or "نشط", i18n.norm(payload.language), rep_id
            ))
            conn.commit()
            return {"status": "SUCCESS"}
    finally:
        conn.close()

@app.delete("/api/reps/{rep_id}")
def delete_sales_rep(rep_id: int):
    conn = get_db_connection()
    if not conn:
        raise HTTPException(status_code=500, detail="Database error")
    try:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM sales_executives WHERE id = %s;", (rep_id,))
            conn.commit()
            return {"status": "SUCCESS"}
    finally:
        conn.close()

# ----------------- مسارات التقويم -----------------
@app.get("/api/calendar")
def get_calendar():
    conn = get_db_connection()
    if not conn:
        return []
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM calendar_events ORDER BY id DESC;")
            return cur.fetchall()
    finally:
        conn.close()

@app.post("/api/calendar")
def create_calendar_event(payload: CalendarEventPayload):
    conn = get_db_connection()
    if not conn:
        raise HTTPException(status_code=500, detail="Database unreachable")
    try:
        with conn.cursor() as cur:
            cur.execute("""
            INSERT INTO calendar_events (customer_name, rep_name, task_type, scheduled_at, location, change_notes, route_code, execution_status)
            VALUES (%s, %s, %s, %s, %s, %s, %s, 'PENDING') RETURNING id;
            """, (
                payload.customer_name, payload.rep_name, payload.task_type,
                payload.scheduled_at, payload.location or "", payload.change_notes or "", payload.route_code or "R-01"
            ))
            new_id = cur.fetchone()["id"]
            conn.commit()
            return {"status": "SUCCESS", "id": new_id}
    finally:
        conn.close()

@app.post("/api/calendar/{cal_id}/update")
def update_calendar_event(cal_id: int, payload: CalendarUpdatePayload):
    conn = get_db_connection()
    if not conn:
        raise HTTPException(status_code=500, detail="Database unreachable")
    try:
        with conn.cursor() as cur:
            cur.execute("""
            UPDATE calendar_events
            SET task_type = %s, route_code = %s, scheduled_at = %s, 
                location = %s, change_notes = %s, execution_status = %s
            WHERE id = %s;
            """, (
                payload.task_type.strip(), payload.route_code or "R-01",
                payload.scheduled_at, payload.location or "",
                payload.change_notes or "", payload.execution_status or "PENDING",
                cal_id
            ))
            conn.commit()
            return {"status": "SUCCESS"}
    finally:
        conn.close()

@app.delete("/api/calendar/{cal_id}")
def delete_calendar_event(cal_id: int):
    conn = get_db_connection()
    if not conn:
        raise HTTPException(status_code=500, detail="Database unreachable")
    try:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM calendar_events WHERE id = %s;", (cal_id,))
            conn.commit()
            return {"status": "SUCCESS"}
    finally:
        conn.close()

# ----------------- مسارات العينات -----------------
@app.get("/api/samples")
def get_samples():
    conn = get_db_connection()
    if not conn:
        return []
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM sample_deliveries ORDER BY id DESC;")
            rows = cur.fetchall()
            for r in rows:
                r["delivery_date"] = str(r.get("delivery_date") or "")
                r["po_value"] = float(r.get("po_value") or 0)
            return rows
    finally:
        conn.close()

@app.post("/api/samples/{sample_id}/feedback")
def submit_sample_feedback(sample_id: int, payload: SampleFeedbackPayload):
    conn = get_db_connection()
    if not conn:
        raise HTTPException(status_code=500, detail="Database unreachable")
    try:
        with conn.cursor() as cur:
            cur.execute("""
            UPDATE sample_deliveries 
            SET status = %s, feedback_notes = %s 
            WHERE id = %s;
            """, (payload.status, payload.feedback_notes or "", sample_id))
            conn.commit()
            return {"status": "SUCCESS"}
    finally:
        conn.close()

@app.post("/api/samples/{sample_id}/convert-po")
def convert_sample_to_po(sample_id: int, payload: SampleConvertPOPayload):
    conn = get_db_connection()
    if not conn:
        raise HTTPException(status_code=500, detail="Database unreachable")
    try:
        with conn.cursor() as cur:
            cur.execute("""
            UPDATE sample_deliveries 
            SET status = 'CONVERTED_PO', converted_po_id = %s, po_value = %s 
            WHERE id = %s RETURNING rep_name;
            """, (payload.po_number.strip(), payload.po_value or 0.0, sample_id))
            row = cur.fetchone()
            if row and row.get("rep_name") and (payload.po_value or 0) > 0:
                cur.execute("""
                UPDATE sales_executives 
                SET achieved_sales = achieved_sales + %s 
                WHERE name = %s;
                """, (payload.po_value, row["rep_name"]))
            conn.commit()
            return {"status": "SUCCESS"}
    finally:
        conn.close()

@app.delete("/api/samples/{sample_id}")
def delete_sample(sample_id: int):
    conn = get_db_connection()
    if not conn:
        raise HTTPException(status_code=500, detail="Database unreachable")
    try:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM sample_deliveries WHERE id = %s;", (sample_id,))
            conn.commit()
            return {"status": "SUCCESS"}
    finally:
        conn.close()

# ----------------- مسارات المنتجات والمصاريف -----------------
class ProductSpecsPayload(BaseModel):
    name_ar: Optional[str] = None
    piece_weight_g: Optional[float] = None
    pieces_per_pack: Optional[float] = None
    packs_per_box: Optional[float] = None


@app.post("/api/products/import")
async def import_products(file: UploadFile = File(...)):
    """
    استيراد ملف المنتجات (Assortment) كما هو: يُحدَّث المنتج الموجود بكوده ويُضاف الجديد.
    يعيد ملخصاً بالمنتجات ذات المواصفات الناقصة أو المتعارضة لاستكمالها.
    """
    raw = await file.read()
    if len(raw) > 20 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="الحد الأقصى لحجم الملف 20 ميجابايت")
    try:
        parsed = catalog.parse_assortment(raw)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.error(f"Product import parse failed: {e}")
        raise HTTPException(status_code=400, detail="تعذر قراءة الملف. تأكد أنه Excel (.xlsx)")
    conn = get_db_connection()
    if not conn:
        raise HTTPException(status_code=500, detail="Database unreachable")
    try:
        with conn.cursor() as cur:
            counts = catalog.upsert_products(cur, parsed["products"])
        conn.commit()
    finally:
        conn.close()
    return {"status": "SUCCESS", "sheet": parsed["sheet"], "total": len(parsed["products"]), **counts,
            "incomplete": parsed["incomplete"], "inconsistent": parsed["inconsistent"]}


@app.get("/api/products/export")
def export_products():
    conn = get_db_connection()
    if not conn:
        raise HTTPException(status_code=500, detail="Database unreachable")
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM products_catalog ORDER BY category NULLS LAST, sku;")
            rows = [dict(r) for r in cur.fetchall()]
    finally:
        conn.close()
    data = catalog.export_xlsx(rows)
    return Response(content=data, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f'attachment; filename="FDC_Products_{datetime.now():%Y-%m-%d}.xlsx"'})


@app.post("/api/products/{sku}/specs")
def update_product_specs(sku: str, payload: ProductSpecsPayload):
    """استكمال مواصفات التعبئة الناقصة يدوياً (مثل عدد الأكياس في الكرتون)"""
    data = {k: v for k, v in payload.dict().items() if v is not None}
    for k in ("piece_weight_g", "pieces_per_pack", "packs_per_box"):
        if k in data and not (0 < float(data[k]) < 100000):
            raise HTTPException(status_code=400, detail="قيمة غير صحيحة")
    if not data:
        return {"status": "NO_CHANGE"}
    conn = get_db_connection()
    if not conn:
        raise HTTPException(status_code=500, detail="Database unreachable")
    try:
        with conn.cursor() as cur:
            sets = ", ".join(f"{k} = %s" for k in data)
            cur.execute(f"UPDATE products_catalog SET {sets}, updated_at = NOW() WHERE sku = %s RETURNING *;",
                        list(data.values()) + [sku])
            row = cur.fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="المنتج غير موجود")
            # عدد الحبات في الكرتون يُعاد حسابه من المواصفات المحدّثة
            if row["pieces_per_pack"] and row["packs_per_box"]:
                cur.execute("UPDATE products_catalog SET pieces_per_box = pieces_per_pack * packs_per_box WHERE sku = %s;", (sku,))
        conn.commit()
        return {"status": "SUCCESS"}
    finally:
        conn.close()


@app.get("/api/products")
def get_products():
    conn = get_db_connection()
    if not conn:
        return []
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM products_catalog ORDER BY category NULLS LAST, sku ASC;")
            return cur.fetchall()
    finally:
        conn.close()

@app.get("/api/expenses")
def get_expenses():
    conn = get_db_connection()
    if not conn:
        return []
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM expenses_log ORDER BY id DESC;")
            rows = cur.fetchall()
            for r in rows:
                r["amount"] = float(r.get("amount") or 0)
                r["created_at_str"] = r["created_at"].strftime("%Y-%m-%d %H:%M") if r.get("created_at") and hasattr(r["created_at"], "strftime") else "—"
            return rows
    finally:
        conn.close()

# ----------------- مسارات الواتساب وسجل الرادار وفصل الجلسة -----------------
@app.get("/api/whatsapp/status")
async def get_whatsapp_status():
    try:
        async with httpx.AsyncClient() as client:
            resp = await client.get("http://127.0.0.1:3001/qr-status", timeout=1.5)
            if resp.status_code == 200:
                data = resp.json()
                return {
                    "connected": bool(data.get("connected")), 
                    "phone": data.get("user"),
                    "qr": data.get("qr"),
                    "state": data.get("status") or ("connected" if data.get("connected") else "connecting")
                }
    except Exception:
        pass
    return {"connected": False, "phone": None, "qr": None, "state": "service_down"}


@app.post("/api/whatsapp/request-qr")
async def request_whatsapp_qr():
    """استئناف الربط وتوليد رمز QR جديد بعد إيقاف المحاولات التلقائية"""
    try:
        async with httpx.AsyncClient() as client:
            resp = await client.post("http://127.0.0.1:3001/start", timeout=4.0)
            return resp.json()
    except Exception:
        raise HTTPException(status_code=503, detail="خدمة الواتساب لا تستجيب")


@app.get("/healthz")
def healthz():
    """فحص صحة الخدمة لـ Railway: الخادم يعمل وقاعدة البيانات تستجيب"""
    conn = get_db_connection()
    if not conn:
        return JSONResponse({"status": "degraded", "database": False}, status_code=503)
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT 1;")
        return {"status": "ok", "database": True}
    except Exception:
        return JSONResponse({"status": "degraded", "database": False}, status_code=503)
    finally:
        conn.close()

@app.post("/api/whatsapp/disconnect")
async def disconnect_whatsapp():
    """فصل الواتساب فوراً، مسح الجلسة من السيرفر، وتصفير قاعدة البيانات"""
    try:
        async with httpx.AsyncClient() as client:
            await client.post("http://127.0.0.1:3001/disconnect", timeout=4.0)
    except Exception:
        pass

    conn = get_db_connection()
    if conn:
        try:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM whatsapp_session_snapshots WHERE session_name = 'operations_main';")
            conn.commit()
        except Exception:
            pass
        finally:
            conn.close()

    return {"status": "DISCONNECTED"}

@app.get("/api/whatsapp/logs")
def get_whatsapp_logs():
    conn = get_db_connection()
    if not conn:
        return []
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM whatsapp_logs ORDER BY id DESC LIMIT 50;")
            rows = cur.fetchall()
            for r in rows:
                if r.get("created_at") and hasattr(r["created_at"], "strftime"):
                    r["created_at"] = r["created_at"].strftime("%H:%M")
                r["sender_phone"] = r.get("sender_phone") or ""
            return rows
    finally:
        conn.close()

# ----------------- مسارات استرجاع وحفظ الجلسات -----------------
@app.get("/api/internal/session-snapshot/{session_name}")
def get_session_snapshot(session_name: str):
    conn = get_db_connection()
    if not conn:
        return Response(status_code=500)
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT snapshot_data FROM whatsapp_session_snapshots WHERE session_name = %s;", (session_name,))
            row = cur.fetchone()
            if row:
                return {"snapshot": row["snapshot_data"]}
            return Response(status_code=404)
    finally:
        conn.close()

@app.post("/api/internal/session-snapshot")
def save_session_snapshot(payload: SessionSnapshotPayload):
    conn = get_db_connection()
    if not conn:
        return Response(status_code=500)
    try:
        with conn.cursor() as cur:
            cur.execute("""
            INSERT INTO whatsapp_session_snapshots (session_name, snapshot_data, updated_at)
            VALUES (%s, %s, NOW())
            ON CONFLICT (session_name) DO UPDATE 
            SET snapshot_data = EXCLUDED.snapshot_data, updated_at = NOW();
            """, (payload.session_name, json.dumps(payload.snapshot)))
            conn.commit()
            return {"status": "SUCCESS"}
    finally:
        conn.close()

@app.delete("/api/internal/session-snapshot/{session_name}")
def delete_session_snapshot(session_name: str):
    conn = get_db_connection()
    if not conn:
        return Response(status_code=500)
    try:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM whatsapp_session_snapshots WHERE session_name = %s;", (session_name,))
            conn.commit()
            return {"status": "SUCCESS"}
    finally:
        conn.close()

@app.get("/", response_class=HTMLResponse)
def serve_dashboard():
    dashboard_path = os.path.join(os.path.dirname(__file__), "dashboard.html")
    if os.path.exists(dashboard_path):
        with open(dashboard_path, "r", encoding="utf-8") as f:
            return f.read()
    return "<h1>dashboard.html not found</h1>"

if __name__ == "__main__":
    import uvicorn
    raw_port = os.getenv("PORT", "8000")
    try:
        clean_port = int(raw_port)
    except Exception:
        clean_port = 8000
    uvicorn.run("main:app", host="0.0.0.0", port=clean_port)
