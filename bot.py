"""
MalStore Original bot.

Ish jarayoni:
  1. Ruxsat berilgan foydalanuvchi Poizon (Dewu) linkini yuboradi.
  2. Bot sahifani ochib, rasmlar va xarakteristikalarni oladi.
  3. Bot narxni so'raydi.
  4. Tayyor post (rasmlar + xarakteristika + narx + "Original" belgisi)
     tasdiq uchun ko'rsatiladi.
  5. Tasdiqlansa — sozlangan kanalga yuboriladi.
"""
from __future__ import annotations

import asyncio
import base64
import html
import json
import logging
import os
import re
import threading
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace

import requests
from bs4 import BeautifulSoup

from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaPhoto,
    KeyboardButton,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
    Update,
    WebAppInfo,
)
from telegram.error import BadRequest
from telegram.ext import (
    Application,
    ApplicationHandlerStop,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    TypeHandler,
    filters,
)

import api
import expenses_link
import hidewin
import instance
import selfupdate
import settings
import store
from scraper import extract_poizon_url, fetch_product
import pdd_api

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
# httpx har bir so'rov manzilini yozadi, manzil ichida esa bot tokeni bor —
# ya'ni token log fayliga va ekranga tushadi. Shuning uchun uni jimlatamiz.
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("malstore-bot")

ALLOWED = {u.lstrip("@").lower() for u in settings.ALLOWED_USERNAMES}
CHANNEL = settings.CHANNEL
BRAND_LABEL = settings.BRAND_LABEL
MAX_IMAGES = settings.MAX_IMAGES
# Telegram Mini App manzili (ochiq HTTPS bo'lishi shart). Bo'sh bo'lsa —
# narxlar oddiy xabar orqali so'raladi.
WEBAPP_URL = settings.WEBAPP_URL
TG_ALBUM_LIMIT = 10  # Telegram sendMediaGroup bir xabarda ko'pi bilan 10 ta qabul qiladi

(
    WAITING_CNY_PRICES,
    WAITING_DELIVERY,
    WAITING_MARKUP,
    WAITING_CONFIRM,
    WAITING_EDIT,
    ORDER_SIZE,
    ORDER_CONTACT,
    ORDER_RECEIPT,
    ORDER_QUESTION,
    ADMIN_REPLY,
    PRODUCT_EDIT,
    PRODUCT_COST,
) = range(12)

# Xaridor buyurtmani tashlab ketsa, shuncha daqiqadan keyin holat tozalanadi
ORDER_TIMEOUT_MINUTES = settings.ORDER_TIMEOUT_MINUTES

# Oldindan to'lov ulushi va karta ma'lumotlari
PREPAY_SHARE = settings.PREPAY_SHARE
CARD_NUMBER = settings.CARD_NUMBER
CARD_HOLDER = settings.CARD_HOLDER

# Bot username — deep link uchun kerak, ishga tushganda aniqlanadi
BOT_USERNAME = ""

# Sayt API'si alohida oqimda ishlaydi; u Telegram'ga xabar yuborishi uchun
# botning o'zi va uning event loop'i kerak (ishga tushganda yoziladi)
APP: Application | None = None
MAIN_LOOP: asyncio.AbstractEventLoop | None = None


def order_link(product_id: str) -> str:
    return f"https://t.me/{BOT_USERNAME}?start={product_id}"


def with_order_footer(caption: str, product_id: str) -> str:
    """Post oxiriga tovar ID'si va buyurtma havolasini qo'shadi."""
    return (
        f"{caption}\n\n"
        f"🆔 Tovar raqami: <b>{product_id}</b>\n"
        f"🛒 <a href=\"{order_link(product_id)}\">Buyurtma berish</a>"
    )

# "50=570", "100ml : 770", "150-970"
VARIANT_PRICE_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(?:ml)?\s*[=:\-–]\s*(\d+(?:\.\d+)?)", re.I)


def detect_variants(*titles: str) -> list[float]:
    """Sarlavhadagi hajmlar: "50ml/100ml/150ml" → [50.0, 100.0, 150.0]"""
    for title in titles:
        if not title:
            continue
        sizes = sorted({float(v) for v in ML_RE.findall(title)})
        if sizes:
            return sizes
    return []

ML_RE = re.compile(r"(\d+(?:\.\d+)?)\s*ml", re.I)
GRAM_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(?:g|gr|gram|克)\b", re.I)
KG_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(?:kg|kilo|公斤|千克)\b", re.I)
# Shisha + quti + himoya upakovkasi uchun qo'shimcha (gramm)
PACKAGING_OVERHEAD_G = 250

# MKExpress tariflari (mkexpress.uz, 26.09.2026). Narx o'zgarsa —
# config.json ichida "delivery_rates" orqali yangilash mumkin.
# Minimal vazn yo'q: 0.4 kg yuk uchun 0.4 kg to'lanadi.
AVTO_KARGO_RATE = settings.AVTO_KARGO_RATE
AVIA_BREND_RATE = settings.AVIA_BREND_RATE

# Atir/suyuqlik aviada qabul qilinmaydi — shuning uchun bunday mahsulotlar
# uchun faqat avto yo'nalishi taklif qilinadi.
LIQUID_HINTS = (
    "香水", "香精", "喷雾", "花露水", "化妆水",
    "eau de", "edt", "edp", "parfum", "perfume", "cologne", "atir",
)


def is_liquid_product(product) -> bool:
    text = f"{product.title_zh} {product.title}".lower()
    return any(hint.lower() in text for hint in LIQUID_HINTS)


# DIQQAT: bu ro'yxatlar tovar saqlangandan keyin ham ishlatiladi, o'shanda
# esa faqat TARJIMA QILINGAN sarlavha bo'ladi (title_zh saqlanmaydi).
# Shuning uchun xitoycha belgilar emas, o'zbekcha/ruscha/inglizcha so'zlar
# kerak. Qisqa bo'laklar boshqa so'z ichiga tushib qolmasin.
SHOE_HINTS = (
    "poyabzal", "oyoq kiyim", "krossovka", "krosovka", "krasovka",
    "botinka", "tufli", "shippak", "sandal", "katorka",
    "кроссовк", "кросовк", "обувь", "ботинк", "туфл", "сандал", "тапочк",
    "sneaker", "shoe", "boot", "slipper", "loafer", "trainer", "runner",
    "air force", "air max", "air jordan", "jordan", "yeezy", "dunk",
    "samba", "gazelle", "campus", "superstar", "ultraboost", "new balance",
)

# Kiyim va aksessuarlar — bularda oyoq o'lchash qo'llanmasi o'rinsiz
APPAREL_HINTS = (
    "kiyim", "ko'ylak", "koylak", "futbolka", "shim", "kurtka", "palto",
    "sviter", "kofta", "jemper", "sharf", "kepka", "qalpoq", "sumka",
    "ryukzak", "soat", "ko'zoynak", "kozoynak", "kamar", "paypoq",
    "футболк", "рубашк", "брюки", "куртк", "толстовк", "худи", "свитер",
    "сумк", "рюкзак", "часы", "очки", "ремен", "носк", "шарф",
    "hoodie", "t-shirt", "tshirt", "shirt", "jacket", "coat", "sweater",
    "sweatshirt", "pants", "trousers", "shorts", "bag", "backpack",
    "watch", "belt", "socks", "glasses",
)


def _title_has(product: dict, hints: tuple) -> bool:
    title = str(product.get("title", "")).lower()
    return any(hint in title for hint in hints)
# Atir narxlari "50 ml" ko'rinishida bo'ladi — bunda razmer so'ralmaydi
ML_LABEL_RE = re.compile(r"\d\s*ml\b", re.I)
# Eski tovarlarda bitta variantli narx "0 ml" deb yozilgan — bu hajm emas,
# aks holda hoodie yoki krossovkada ham razmer so'ralmay qolardi
ZERO_ML_RE = re.compile(r"^0\s*(ml)?$", re.I)


def needs_size(product: dict) -> bool:
    """Atir/suyuqlikdan boshqa hamma narsada razmer so'raladi."""
    labels = " ".join(
        k for k in product.get("prices", {}) if not ZERO_ML_RE.match(k.strip())
    )
    if ML_LABEL_RE.search(labels):
        return False
    title = product.get("title", "").lower()
    return not any(hint.lower() in title for hint in LIQUID_HINTS)


def is_footwear(product: dict) -> bool:
    return _title_has(product, SHOE_HINTS)


def is_apparel(product: dict) -> bool:
    return _title_has(product, APPAREL_HINTS)


def wants_foot_guide(product: dict) -> bool:
    """Oyoq o'lchash qo'llanmasi yuborilsinmi.

    Kiyim/aksessuar ekani aniq bilinmasa ham yuboramiz: do'kon asosan
    poyabzal sotadi, tarjima qilingan sarlavhada esa tovar turi har doim
    ham ko'rinib turmaydi (masalan «Skechers GO WALK ...» uzun tavsifi).
    """
    return is_footwear(product) or not is_apparel(product)


SIZE_GUIDE = (
    "📐 <b>Oyoq o'lchamini qanday aniqlash</b>\n\n"
    "1️⃣ Oq qog'ozni yerga qo'yib, bir chetini devorga tirang.\n"
    "2️⃣ Tovoningiz devorga tegib tursin — qog'oz ustida tik turing.\n"
    "3️⃣ Eng uzun barmoq uchini qalam bilan belgilang.\n"
    "4️⃣ Devordan belgigacha masofani <b>santimetrda</b> o'lchang.\n\n"
    "💡 Kechqurun o'lchang — kun davomida oyoq biroz kengayadi.\n"
    "💡 Ikkala oyoqni o'lchab, kattasini oling.\n"
    "💡 Paypoq bilan o'lchang.\n\n"
    "📊 <b>Taxminiy jadval (EU):</b>\n"
    "<pre>"
    "22.0 sm — 35     26.0 sm — 41\n"
    "22.5 sm — 36     26.5 sm — 42\n"
    "23.0 sm — 37     27.0 sm — 43\n"
    "23.5 sm — 37.5   27.5 sm — 43.5\n"
    "24.0 sm — 38     28.0 sm — 44\n"
    "24.5 sm — 39     28.5 sm — 45\n"
    "25.0 sm — 39.5   29.0 sm — 46\n"
    "25.5 sm — 40.5   29.5 sm — 46.5"
    "</pre>\n"
    "Ikkilansangiz santimetrni ham yozing (masalan: <b>26.5 sm</b>) — "
    "operator tekshirib beradi."
)

LETTER_SIZES = {"xs", "s", "m", "l", "xl", "xxl", "xxxl", "2xl", "3xl", "4xl"}


def clean_size(text: str) -> str | None:
    """Kiritilgan razmerni tozalaydi. Tushunarsiz bo'lsa None."""
    value = " ".join(text.split())[:20].strip()
    if not value:
        return None
    if value.lower().replace(" ", "") in LETTER_SIZES:
        return value.upper()
    return value if any(ch.isdigit() for ch in value) else None


MKEXPRESS_URL = "https://mkexpress.uz/en"
# Reys kodining boshi yo'nalishni bildiradi
FLIGHT_PREFIXES = {"KM": "Aviapochta", "AK": "Avto Kargo", "AP": "Avto Pochta"}
# Mahsulot Xitoy omboriga yetib borishi uchun kerakli kunlar
WAREHOUSE_BUFFER_DAYS = 3
# Qadoqlash tugagach yo'ldagi kunlar (mkexpress.uz tariflaridan)
TRANSIT_DAYS = {"Aviapochta": (2, 7), "Avto Kargo": (10, 20), "Avto Pochta": (15, 25)}

MONTHS = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}


def _parse_flight_date(text: str, today: date) -> date | None:
    """"2 Oct" → date. Saytda yil yozilmaydi, shuning uchun uni o'zimiz topamiz."""
    match = re.match(r"(\d{1,2})\s+([A-Za-z]+)", text.strip())
    if not match:
        return None
    month = MONTHS.get(match.group(2)[:3].lower())
    if not month:
        return None
    day = int(match.group(1))
    try:
        parsed = date(today.year, month, day)
    except ValueError:
        return None
    # Yil almashgan bo'lsa (masalan dekabr → yanvar) keyingi yilga o'tkazamiz
    if parsed < today - timedelta(days=60):
        parsed = date(today.year + 1, month, day)
    return parsed


def fetch_flights() -> list[dict]:
    """mkexpress.uz dan reyslar jadvali: kod, yo'nalish, oxirgi qadoqlash kuni."""
    today = date.today()
    response = requests.get(
        MKEXPRESS_URL, timeout=15,
        headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/131.0"},
    )
    section = BeautifulSoup(response.text, "lxml").select_one("#reyslar")
    if not section:
        return []

    flights = []
    for article in section.select("article"):
        code_el = article.select_one("span")
        if not code_el:
            continue
        code = code_el.get_text(strip=True)
        route = FLIGHT_PREFIXES.get(code[:2].upper())
        paragraphs = [p.get_text(" ", strip=True) for p in article.select("p")]
        # ["27 Sept", "packing starts", "28 Sept", "last packing day", ...]
        last_packing = None
        for i, text in enumerate(paragraphs):
            if "last packing" in text.lower() and i > 0:
                last_packing = _parse_flight_date(paragraphs[i - 1], today)
        if route and last_packing:
            flights.append({"code": code, "route": route, "last_packing": last_packing})
    return flights


def pick_flight(route: str) -> tuple[dict | None, str]:
    """(reys, holat). Holat: "ok" | "ulgurmaydi" | "xato"."""
    try:
        flights = fetch_flights()
    except Exception as e:
        log.warning("reyslar jadvalini olib bo'lmadi: %s", e)
        return None, "xato"

    deadline = date.today() + timedelta(days=WAREHOUSE_BUFFER_DAYS)
    candidates = [f for f in flights if f["route"] == route and f["last_packing"] >= deadline]
    if not candidates:
        return None, "ulgurmaydi"

    flight = min(candidates, key=lambda f: f["last_packing"])
    low, high = TRANSIT_DAYS.get(route, (10, 20))
    flight["arrival_from"] = flight["last_packing"] + timedelta(days=low)
    flight["arrival_to"] = flight["last_packing"] + timedelta(days=high)
    return flight, "ok"


def estimate_weight(title: str, specs: dict[str, str]) -> tuple[float | None, str]:
    """Upakovka bilan taxminiy vazn (kg) va uning izohi.

    Google qidiruvi ishonchsiz (natijalar kod ichidan soxta raqam beradi),
    shuning uchun avval sahifadagi ochiq vazn, keyin hajmdan (ml) taxmin.
    """
    for key, value in specs.items():
        text = f"{key} {value}"
        kg_match = KG_RE.search(text)
        if kg_match:
            return float(kg_match.group(1)), f"sahifadagi ma'lumot ({value})"
        gram_match = GRAM_RE.search(text)
        if gram_match:
            return float(gram_match.group(1)) / 1000, f"sahifadagi ma'lumot ({value})"

    volumes = sorted({float(v) for v in ML_RE.findall(title)})
    if volumes:
        biggest = volumes[-1]
        kg = (biggest + PACKAGING_OVERHEAD_G) / 1000
        if len(volumes) > 1:
            sizes = ", ".join(f"{v:g}ml→{(v + PACKAGING_OVERHEAD_G) / 1000:.2f}kg" for v in volumes)
            return kg, f"hajmdan taxmin ({sizes}); eng kattasi olindi"
        return kg, f"{biggest:g}ml hajmdan taxmin"

    return None, "aniqlanmadi"

CBU_CNY_URL = "https://cbu.uz/uz/arkhiv-kursov-valyut/json/CNY/"
# CBU'ga ulanib bo'lmasa shu kurs ishlatiladi (config.json orqali o'zgartiriladi)
FALLBACK_CNY_RATE = settings.FALLBACK_CNY_RATE


def fetch_cny_rate() -> tuple[float, str]:
    """(kurs, sana) — O'zbekiston Markaziy bankidan CNY→UZS kursi."""
    try:
        data = requests.get(CBU_CNY_URL, timeout=10).json()
        return float(data[0]["Rate"]), data[0]["Date"]
    except Exception as e:
        log.warning("CBU kursini olib bo'lmadi: %s", e)
        return FALLBACK_CNY_RATE, "zaxira kurs"


def parse_amount(text: str) -> float | None:
    """Matndan sonni ajratadi: "¥770", "300 000", "1,250.5" → float."""
    cleaned = text.replace(" ", "").replace(",", "").replace(" ", "")
    match = re.search(r"\d+(?:\.\d+)?", cleaned)
    return float(match.group(0)) if match else None


def format_uzs(amount: float) -> str:
    """So'mni eng yaqin 1000 ga yaxlitlab, chiroyli ko'rinishda qaytaradi."""
    rounded = int(round(amount / 1000.0)) * 1000
    return f"{rounded:,}".replace(",", " ") + " so'm"


def prepay_for(product: dict, variant: str) -> tuple[str, bool]:
    """Oldindan to'lov: (matn, tannarxdanmi).

    Odatda — mahsulotning tannarxi (yetkazib berish va ustamasiz). Eski
    tovarlarda tannarx saqlanmagan, ularda narxning PREPAY_SHARE ulushi.
    Bot ham, sayt ham shu yerdan hisoblaydi.
    """
    prepay_text = (product.get("base_prices") or {}).get(variant, "")
    if prepay_text:
        return prepay_text, True
    price_value = parse_amount(product.get("prices", {}).get(variant, "")) or 0.0
    return (format_uzs(price_value * PREPAY_SHARE) if price_value else "—"), False


def apply_markup(base_uzs: float, markup_text: str) -> float | None:
    """Ustamani qo'llaydi: "20%" → foiz, "300000" → so'mda qo'shimcha."""
    text = markup_text.strip().replace(" ", "").replace(",", "")
    if text.endswith("%"):
        percent = parse_amount(text[:-1])
        return None if percent is None else base_uzs * (1 + percent / 100)
    added = parse_amount(text)
    return None if added is None else base_uzs + added


def is_allowed(update: Update) -> bool:
    user = update.effective_user
    if not user or not user.username:
        return False
    if user.username.lower() in ALLOWED:
        # Buyurtma xabarlarini yuborish uchun ID'sini eslab qolamiz
        store.remember_admin(user.id)
        return True
    return False


async def deny(update: Update) -> None:
    await update.effective_message.reply_text(
        "Kechirasiz, sizda bu botdan foydalanish huquqi yo'q."
    )


# ---------- adminga xabar yuborish ----------

def admin_targets() -> list[int]:
    """Sozlamadagi ADMIN_ID'lar + botga yozib ID'si eslab qolingan adminlar.

    Ikkalasi birlashtiriladi: sozlama yangi serverda ham ishlaydi, eslab
    qolingani esa config o'zgarmasdan yangi admin qo'shilganda ishlaydi.
    """
    ids = list(settings.ADMIN_IDS)
    try:
        ids += store.admin_ids()
    except Exception as e:
        log.warning("admin ro'yxati bazadan olinmadi: %s", e)
    return list(dict.fromkeys(ids))


def customer_line(user) -> str:
    """"Ism Familiya (@username)" — xabarda mijozni ko'rsatish uchun."""
    if not user:
        return "—"
    line = html.escape(user.full_name or str(user.id))
    if user.username:
        line += f" (@{html.escape(user.username)})"
    return line


def reply_rows(user) -> list[list[InlineKeyboardButton]]:
    """Adminga ketadigan xabarlardagi javob tugmalari.

    Birinchisi — bot orqali javob: mijoz javobni shu botdan oladi, ya'ni
    admin o'zining shaxsiy raqamini/akkauntini ochib qo'ymaydi va yozishmalar
    bot ichida qoladi. Ikkinchisi — kerak bo'lsa shaxsiy chatni ochish.
    """
    if not user:
        return []
    url = f"https://t.me/{user.username}" if user.username else f"tg://user?id={user.id}"
    return [
        [InlineKeyboardButton("✍️ Bot orqali javob berish", callback_data=f"rep:{user.id}")],
        [InlineKeyboardButton("👤 Shaxsiy chatda ochish", url=url)],
    ]


def reply_button(user) -> InlineKeyboardMarkup | None:
    rows = reply_rows(user)
    return InlineKeyboardMarkup(rows) if rows else None


async def notify_admins(
    context: ContextTypes.DEFAULT_TYPE, text: str, keyboard=None
) -> int:
    """Barcha adminlarga xabar yuboradi, nechtasiga yetgani qaytadi."""
    delivered = 0
    for admin in admin_targets():
        try:
            await context.bot.send_message(
                chat_id=admin, text=text, parse_mode="HTML",
                reply_markup=keyboard, disable_web_page_preview=True,
            )
            delivered += 1
        except BadRequest as e:
            # tg://user?id=... tugmasini Telegram ba'zan qabul qilmaydi —
            # xabarning o'zi yo'qolib ketmasin, tugmasiz qayta yuboramiz
            log.warning("adminga tugma bilan ketmadi (%s): %s", admin, e)
            try:
                await context.bot.send_message(
                    chat_id=admin, text=text, parse_mode="HTML",
                    disable_web_page_preview=True,
                )
                delivered += 1
            except Exception as inner:
                log.warning("adminga xabar yetmadi (%s): %s", admin, inner)
        except Exception as e:
            log.warning("adminga xabar yetmadi (%s): %s", admin, e)

    if not delivered:
        log.warning(
            "Xabar hech bir adminga yetmadi. ADMIN_ID sozlanganmi? "
            "(hozirgi ro'yxat: %s)", admin_targets() or "bo'sh"
        )
    return delivered


async def relay_to_admins(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Mijozning erkin xabarini operatorga yetkazadi.

    Shu tufayli yozishmalar bot ichida ko'rinadi — admin mijozning
    shaxsiy chatiga kirmasdan ham savol-javobni kuzata oladi.
    """
    message = update.effective_message
    user = update.effective_user
    text = (message.text or message.caption or "").strip()

    lines = ["💬 <b>Mijozdan xabar</b>", "", f"👤 {customer_line(user)}"]
    product = context.user_data.get("order_product")
    if product:
        lines.append(
            f"🛍 {html.escape(product.get('title', '')[:50])} "
            f"(🆔 {product.get('id', '')})"
        )
    if text:
        lines.append("")
        lines.append(html.escape(text))

    keyboard = reply_button(user)
    if message.photo:
        # Rasmni ham ko'rsatamiz — "shu tovarmi?" degan savollar uchun
        for admin in admin_targets():
            try:
                await context.bot.send_photo(
                    chat_id=admin, photo=message.photo[-1].file_id,
                    caption="\n".join(lines), parse_mode="HTML",
                    reply_markup=keyboard,
                )
            except Exception as e:
                log.warning("mijoz rasmi adminga yetmadi (%s): %s", admin, e)
        return
    await notify_admins(context, "\n".join(lines), keyboard)


# ---------- admin bot orqali javob beradi ----------

async def admin_reply_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """«✍️ Bot orqali javob berish» tugmasi bosildi."""
    query = update.callback_query
    if not is_allowed(update):
        await query.answer("Sizda ruxsat yo'q", show_alert=True)
        return ConversationHandler.END
    await query.answer()

    context.user_data["reply_to"] = int(query.data.split(":")[1])
    await query.message.reply_text(
        "✍️ Javobingizni yozing — mijozga <b>bot nomidan</b> yuboriladi.\n"
        "Rasm ham yuborishingiz mumkin.\n\n"
        "Bekor qilish: /cancel",
        parse_mode="HTML",
    )
    return ADMIN_REPLY


async def handle_admin_reply(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    customer_id = context.user_data.get("reply_to")
    message = update.message
    if not customer_id:
        await message.reply_text("Kimga javob berishni topa olmadim. Tugmani qaytadan bosing.")
        return ConversationHandler.END

    header = "👤 <b>Operator:</b>"
    try:
        if message.photo:
            caption = f"{header}\n{html.escape(message.caption or '')}".strip()
            await context.bot.send_photo(
                chat_id=customer_id, photo=message.photo[-1].file_id,
                caption=caption, parse_mode="HTML",
            )
        else:
            await context.bot.send_message(
                chat_id=customer_id,
                text=f"{header}\n\n{html.escape(message.text or '')}",
                parse_mode="HTML",
            )
        await message.reply_text(
            "✅ Mijozga yuborildi.",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton(
                "✍️ Yana yozish", callback_data=f"rep:{customer_id}"
            )]]),
        )
    except Exception as e:
        log.warning("mijozga javob yetmadi (%s): %s", customer_id, e)
        await message.reply_text(
            f"❌ Yuborilmadi: {e}\n"
            "Mijoz botni bloklagan yoki chatni o'chirgan bo'lishi mumkin."
        )

    context.user_data.pop("reply_to", None)
    return ConversationHandler.END


SPEC_EMOJI = {
    "Xushbo'y hid turi": "🌳",
    "Eng sezilarli hid": "👃",
    "Yuqori notalar": "🔝",
    "O'rta notalar": "💫",
    "Asosiy notalar": "🌙",
    "Versiya": "🔖",
    "Model": "🏷",
    "Chiqarilgan sana": "📅",
    "Hajmi": "🧴",
    "O'lchami": "📏",
    "Rangi": "🎨",
    "Materiali": "🧵",
    "Brend": "™️",
    "Asosiy rang": "🎨",
    "Qo'shimcha rang": "🖌",
    "Xususiyatlari": "⚡",
    "Taglik materiali": "👟",
    "Burun shakli": "👞",
    "Poshna turi": "📐",
    "Mavsum": "🍃",
    "Kimga mo'ljallangan": "👤",
    "Bog'lash usuli": "🔗",
}
DIVIDER = "➖➖➖➖➖➖➖➖➖➖"
# Telegram rasm ostidagi matn uchun chegara
TG_CAPTION_LIMIT = 1024


def build_caption(title: str, specs: dict[str, str], prices: dict[str, str]) -> str:
    """Post matni. Yetkazib berish sanasi ataylab yozilmaydi — reys jadvali
    o'zgarib turadi, mijozga aniq kun aytib qo'yish esa noto'g'ri bo'ladi."""
    def blocks(spec_items: list[tuple[str, str]]) -> str:
        lines = []
        if title:
            lines.append(f"✨ <b>{html.escape(title)}</b>")
            lines.append("")
        lines.append(DIVIDER)
        lines.append(f"💎 <b>100% {html.escape(BRAND_LABEL.upper())}</b>")
        lines.append("🔍 Poizon (得物) rasmiy tekshiruvidan o'tgan")
        lines.append("📦 Original quti va hujjatlari bilan")
        lines.append(DIVIDER)
        if spec_items:
            lines.append("")
            lines.append("📋 <b>Xususiyatlari:</b>")
            for key, value in spec_items:
                emoji = SPEC_EMOJI.get(key, "▪️")
                lines.append(f"{emoji} <b>{html.escape(key)}:</b> {html.escape(value)}")
        lines.append("")
        if len(prices) == 1:
            only_price = next(iter(prices.values()))
            lines.append(f"💰 <b>Narxi:</b> {html.escape(only_price)}")
        else:
            lines.append("💰 <b>Narxlari:</b>")
            for label, value in prices.items():
                lines.append(f"🧴 <b>{html.escape(label)}</b> — {html.escape(value)}")
        lines.append("")
        lines.append(html.escape(CHANNEL))
        return "\n".join(lines)

    # Chegaraga sig'masa, xususiyatlarni oxiridan boshlab kamaytiramiz
    items = list(specs.items())
    while True:
        caption = blocks(items)
        if len(caption) <= TG_CAPTION_LIMIT or not items:
            return caption
        items.pop()


def build_media_chunks(images: list[bytes], caption: str) -> list[list[InputMediaPhoto]]:
    """Rasmlarni Telegram albom limiti (10 ta)ga bo'lib, birinchi bo'lakning
    birinchi rasmiga caption qo'shib qaytaradi."""
    chunks = [images[i : i + TG_ALBUM_LIMIT] for i in range(0, len(images), TG_ALBUM_LIMIT)]
    result = []
    for i, chunk in enumerate(chunks):
        media = [
            InputMediaPhoto(
                b,
                caption=caption if i == 0 and j == 0 else None,
                parse_mode="HTML" if i == 0 and j == 0 else None,
            )
            for j, b in enumerate(chunk)
        ]
        result.append(media)
    return result


async def send_product_post(
    send_photo, send_media_group, send_text, images: list[bytes], caption: str
) -> list:
    """images soniga qarab: 0 -> matn, 1 -> bitta rasm, 2+ -> albom(lar).

    Yuborilgan xabarlarni qaytaradi — keyin tovarni tahrirlash/o'chirish
    uchun ularning raqamlari kerak bo'ladi.
    """
    sent: list = []
    if not images:
        sent.append(await send_text(caption))
        return sent
    if len(images) == 1:
        sent.append(await send_photo(images[0], caption))
        return sent
    for media in build_media_chunks(images, caption):
        result = await send_media_group(media)
        sent.extend(result if isinstance(result, (list, tuple)) else [result])
    return sent


def photo_ids(messages) -> list[str]:
    """Kanalga yuborilgan rasmlarning file_id'lari (eng katta o'lchami) —
    sayt rasmlarni shu orqali Telegram'dan oladi."""
    return [m.photo[-1].file_id for m in messages if m and getattr(m, "photo", None)]


# Saytdagi «Telegram'da kuzatish» havolasi: /start o12_<token>
SITE_ORDER_ARG_RE = re.compile(r"^o(\d{1,7})_([0-9a-f]{20})$")


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """/start — xaridor uchun buyurtma, admin uchun tovar joylash."""
    if context.args:
        m = SITE_ORDER_ARG_RE.match(context.args[0])
        if m:
            return await link_site_order(update, context, int(m.group(1)), m.group(2))
        # Kanaldagi havola bosilganda: /start 101
        return await show_product_for_order(update, context, context.args[0])

    if is_allowed(update):
        await update.message.reply_text(
            "Salom! Poizon (Dewu) mahsulot linkini yuboring — men rasmlar va "
            "xarakteristikalarini olib, narxni so'rayman."
        )
        return ConversationHandler.END

    await update.message.reply_text(
        f"Assalomu alaykum! 👋\n\n"
        f"Buyurtma berish uchun {CHANNEL} kanalimizdan tovarni tanlang va "
        "post ostidagi «🛒 Buyurtma berish» havolasini bosing.\n\n"
        "Yoki tovar raqamini yozing (masalan: 101)"
    )
    return ConversationHandler.END


async def link_site_order(
    update: Update, context: ContextTypes.DEFAULT_TYPE, order_no: int, token: str
) -> int:
    """Saytdan buyurtma bergan mijoz uni Telegram'iga uladi: endi holat
    xabarlari unga keladi, to'lanmagan bo'lsa chekni shu yerda yuborishi mumkin."""
    order = store.get_order(order_no) if api.check_order_token(order_no, token) else None
    if not order:
        await update.message.reply_text("Buyurtma topilmadi. Havolani saytdan qayta oching.")
        return ConversationHandler.END

    user = update.effective_user
    order = store.link_order_user(order_no, user.id, user.username) or order
    product = store.get_product(order["product_id"]) or {}
    variant = order.get("variant", "")

    lines = [
        f"✅ Buyurtma <b>#{order_no}</b> Telegram'ingizga ulandi.",
        "Holati o'zgarganda shu yerga xabar keladi.",
        "",
        f"🛍 {html.escape(product.get('title', '')[:60])}",
        f"📦 {html.escape(variant)} — {html.escape(order.get('price') or '—')}",
    ]
    if order.get("size"):
        lines.append(f"📏 Razmer: {html.escape(order['size'])}")
    lines.append(f"📋 Holat: <b>{html.escape(order.get('status', ''))}</b>")

    awaiting = bool(CARD_NUMBER) and order.get("status") == "to'lov kutilmoqda"
    if awaiting:
        # handle_order_receipt shu ma'lumotlar bilan ishlaydi
        context.user_data.update(
            order_no=order_no, order_product=product, order_variant=variant,
            order_size=order.get("size", ""), phone=order.get("phone", ""),
            prepay=order.get("prepay") or "—",
            prepay_by_cost=prepay_for(product, variant)[1],
        )
        lines += [
            "",
            f"💳 Oldindan to'lov: <b>{html.escape(order.get('prepay') or '—')}</b>",
            f"Karta: <code>{html.escape(CARD_NUMBER)}</code>",
        ]
        if CARD_HOLDER:
            lines.append(f"👤 {html.escape(CARD_HOLDER)}")
        lines += ["", "Chekni saytda yuklamagan bo'lsangiz — <b>rasmini shu yerga yuboring</b> 📸"]

    await update.message.reply_text("\n".join(lines), parse_mode="HTML")
    return ORDER_RECEIPT if awaiting else ConversationHandler.END


async def show_product_for_order(
    update: Update, context: ContextTypes.DEFAULT_TYPE, product_id: str
) -> int:
    product = store.get_product(product_id)
    if not product:
        await update.message.reply_text(
            f"❌ {product_id} raqamli tovar topilmadi.\n"
            f"Raqamni tekshiring yoki {CHANNEL} kanalidan tanlang."
        )
        return ConversationHandler.END

    context.user_data["order_product"] = product

    lines = [f"🛍 <b>{html.escape(product['title'])}</b>", ""]
    lines.append(f"🆔 Tovar raqami: <b>{product['id']}</b>")
    lines.append("")
    lines.append("Qaysi variantni olasiz?")

    await update.message.reply_text(
        "\n".join(lines), parse_mode="HTML",
        reply_markup=order_keyboard(product),
    )
    await notify_order_started(update, context, product)
    return ORDER_CONTACT


async def notify_order_started(
    update: Update, context: ContextTypes.DEFAULT_TYPE, product: dict
) -> None:
    """Mijoz «🛒 Buyurtma berish» tugmasini bosdi — admin darhol bilsin."""
    user = update.effective_user
    if not user or user.id in admin_targets():
        return  # admin o'z havolasini tekshirayotgan bo'lsa xabar kerak emas
    # Bir tovarni qayta-qayta ochsa, takror xabar bormasin
    if context.user_data.get("notified_product") == product.get("id"):
        return
    context.user_data["notified_product"] = product.get("id")

    lines = ["🛒 <b>Mijoz zakaz qilyapti</b>", ""]
    lines += product_summary(context)
    lines.append(f"👤 {customer_line(user)}")
    if not product.get("base_prices"):
        lines.append("")
        lines.append(
            f"⚠️ Tannarx saqlanmagan — oldindan to'lov {PREPAY_SHARE:.0%} olinadi "
            f"va tannarxni qoplamasligi mumkin. Tuzatish: /tannarx {product.get('id', '')}"
        )

    try:
        await notify_admins(context, "\n".join(lines), reply_button(user))
    except Exception:
        log.exception("«zakaz boshlandi» xabari yuborilmadi")


def order_keyboard(product: dict) -> InlineKeyboardMarkup:
    """Variant tugmalari + «Savol berish» + «Bekor qilish»."""
    prices = product.get("prices", {})
    buttons = [
        [InlineKeyboardButton(f"{label} — {price}", callback_data=f"buy:{i}")]
        for i, (label, price) in enumerate(prices.items())
    ]
    # Tovar raqami callback ichida yuradi — tugma eski xabardan, suhbat
    # tugaganidan keyin bosilsa ham tovarni topa olamiz
    buttons.append([
        InlineKeyboardButton("❓ Savol berish", callback_data=f"ask:{product.get('id', '')}")
    ])
    buttons.append([InlineKeyboardButton("❌ Bekor qilish", callback_data="buy:cancel")])
    return InlineKeyboardMarkup(buttons)


async def handle_order_variant(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()

    if query.data == "buy:cancel":
        await query.edit_message_text("Buyurtma bekor qilindi.")
        context.user_data.clear()
        return ConversationHandler.END

    product = context.user_data.get("order_product", {})
    labels = list(product.get("prices", {}).keys())
    index = int(query.data.split(":")[1])
    if index >= len(labels):
        await query.edit_message_text("Variant topilmadi. Qaytadan urinib ko'ring.")
        return ConversationHandler.END

    context.user_data["order_variant"] = labels[index]
    await query.edit_message_text(
        f"Tanlandi: <b>{html.escape(labels[index])}</b> — "
        f"{html.escape(product['prices'][labels[index]])}",
        parse_mode="HTML",
    )

    if needs_size(product):
        return await ask_for_size(query.message, product)
    return await ask_for_phone(query.message)


async def ask_for_size(message, product: dict) -> int:
    """Razmerni so'raydi; oyoq kiyim bo'lsa o'lchash qo'llanmasi bilan."""
    if wants_foot_guide(product):
        await message.reply_text(SIZE_GUIDE, parse_mode="HTML")
        await message.reply_text(
            "📏 <b>Razmeringizni kiriting.</b>\n"
            "Masalan: <b>42</b> yoki <b>26.5 sm</b>",
            parse_mode="HTML",
            reply_markup=ReplyKeyboardRemove(),
        )
    else:
        await message.reply_text(
            "📏 <b>Razmeringizni kiriting.</b>\n"
            "Masalan: <b>42</b>, <b>26.5 sm</b> yoki <b>M</b> / <b>L</b> / <b>XL</b>",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton(
                "📐 Oyoq o'lchamini qanday o'lchash", callback_data="size:guide"
            )]]),
        )
    return ORDER_SIZE


async def send_size_guide(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """«Qanday o'lchash» tugmasi — qo'llanmani yuboradi, bosqich o'zgarmaydi."""
    query = update.callback_query
    await query.answer()
    await query.message.reply_text(SIZE_GUIDE, parse_mode="HTML")
    return ORDER_SIZE


async def handle_order_size(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    size = clean_size(update.message.text or "")
    if not size:
        await update.message.reply_text(
            "Razmerni tushunmadim. Raqam bilan yozing — masalan: 42 yoki 26.5 sm"
        )
        return ORDER_SIZE

    context.user_data["order_size"] = size
    await update.message.reply_text(f"📏 Razmer: <b>{html.escape(size)}</b>", parse_mode="HTML")
    return await ask_for_phone(update.message)


async def ask_for_phone(message) -> int:
    await message.reply_text(
        "📞 Telefon raqamingizni yuboring — operator siz bilan bog'lanadi.",
        reply_markup=ReplyKeyboardMarkup(
            [[KeyboardButton("📱 Raqamni yuborish", request_contact=True)]],
            resize_keyboard=True, one_time_keyboard=True,
        ),
    )
    return ORDER_CONTACT


def product_summary(context: ContextTypes.DEFAULT_TYPE) -> list[str]:
    """Adminga ketadigan xabarlarda takrorlanadigan tovar qatorlari."""
    product = context.user_data.get("order_product", {})
    variant = context.user_data.get("order_variant", "")
    prices = product.get("prices", {})
    # Variant tanlangan bo'lsa o'shaning narxi, bo'lmasa hammasi
    price_text = prices.get(variant) or " · ".join(prices.values()) or "—"

    lines = [
        f"🛍 <b>{html.escape(product.get('title', '')[:60])}</b>",
        f"🆔 {product.get('id', '—')} · 💰 {html.escape(price_text)}",
    ]
    if variant:
        lines.append(f"📦 Variant: {html.escape(variant)}")
    if context.user_data.get("order_size"):
        lines.append(f"📏 Razmer: {html.escape(context.user_data['order_size'])}")
    return lines


async def ask_question_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Mijoz «❓ Savol berish» tugmasini bosdi."""
    query = update.callback_query
    await query.answer()

    product_id = query.data.split(":", 1)[1]
    product = context.user_data.get("order_product")
    # Suhbat vaqti tugaganidan keyin bosilgan bo'lsa — tovarni qayta topamiz
    if not product or str(product.get("id")) != product_id:
        product = store.get_product(product_id)
        if not product:
            await query.message.reply_text(
                "Tovar topilmadi. Tovar raqamini yuboring (masalan: 101)."
            )
            return ConversationHandler.END
        context.user_data["order_product"] = product
        context.user_data.pop("order_variant", None)

    await query.message.reply_text(
        "❓ Savolingizni yozing — operator tez orada javob beradi.\n"
        "Bekor qilish: /cancel",
        reply_markup=ReplyKeyboardRemove(),
    )
    return ORDER_QUESTION


async def handle_question(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Savol matni keldi — adminga yuboramiz."""
    question = (update.message.text or "").strip()
    if len(question) < 3:
        await update.message.reply_text("Savolni to'liqroq yozing.")
        return ORDER_QUESTION

    product = context.user_data.get("order_product", {})
    user = update.effective_user

    lines = ["❓ <b>Yangi savol</b>", ""]
    lines += product_summary(context)
    lines.append(f"👤 {customer_line(user)}")
    if context.user_data.get("phone"):
        lines.append(f"📞 {html.escape(context.user_data['phone'])}")
    lines.append("")
    lines.append(f"💬 <i>{html.escape(question)}</i>")

    await notify_admins(context, "\n".join(lines), reply_button(user))

    await update.message.reply_text(
        "✅ Savolingiz operatorga yuborildi — tez orada javob beradi."
    )

    # Savol bergani buyurtmani to'xtatmasin — mijozni o'z bosqichiga qaytaramiz
    if context.user_data.get("order_no"):
        await update.message.reply_text(
            "📸 To'lov chekini shu yerga yuborishingiz mumkin."
        )
        return ORDER_RECEIPT
    if product.get("prices"):
        await update.message.reply_text(
            "Buyurtma berishda davom etasizmi?",
            reply_markup=order_keyboard(product),
        )
        return ORDER_CONTACT
    context.user_data.clear()
    return ConversationHandler.END


async def handle_order_contact(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    message = update.message
    phone = message.contact.phone_number if message.contact else (message.text or "").strip()
    if len(phone) < 7:
        # Raqamda hech bo'lmasa bitta son bo'ladi — sonsiz matn bu savol,
        # ya'ni mijoz yozmoqchi. Uni javobsiz qoldirmay operatorga yetkazamiz.
        if not any(ch.isdigit() for ch in phone):
            await relay_to_admins(update, context)
            await message.reply_text(
                "✅ Xabaringiz operatorga yuborildi — tez orada javob beradi.\n\n"
                "Buyurtmani davom ettirish uchun telefon raqamingizni yuboring."
            )
            return ORDER_CONTACT
        await message.reply_text("Raqam to'g'ri ko'rinmayapti. Masalan: +998901234567")
        return ORDER_CONTACT

    product = context.user_data.get("order_product", {})
    variant = context.user_data.get("order_variant", "")
    size = context.user_data.get("order_size", "")
    if not product:
        await message.reply_text("Buyurtma ma'lumoti yo'qoldi. Qaytadan boshlang.")
        return ConversationHandler.END

    user = update.effective_user
    price_text = product.get("prices", {}).get(variant, "")
    prepay_text, by_cost = prepay_for(product, variant)

    order_no = store.add_order(
        product_id=product["id"],
        variant=variant,
        user={"id": user.id, "username": user.username, "name": user.full_name},
        phone=phone,
        price=price_text,
        prepay=prepay_text,
        size=size,
    )
    context.user_data["order_no"] = order_no
    context.user_data["prepay"] = prepay_text
    context.user_data["prepay_by_cost"] = by_cost
    context.user_data["phone"] = phone

    lines = [
        f"📋 Buyurtma <b>#{order_no}</b> rasmiylashtirildi",
        "",
        f"🛍 {html.escape(product['title'][:60])}",
        f"📦 {html.escape(variant)} — {html.escape(price_text)}",
    ]
    if size:
        lines.append(f"📏 Razmer: <b>{html.escape(size)}</b>")
    lines.append("")
    if by_cost:
        lines += [
            f"💳 <b>Oldindan to'lov: {html.escape(prepay_text)}</b>",
            "   Bu — mahsulotning o'z narxi.",
            "   Yetkazib berish va xizmat haqi tovar kelganda to'lanadi.",
        ]
    else:
        lines += [
            f"💳 <b>Oldindan to'lov ({PREPAY_SHARE:.0%}): {html.escape(prepay_text)}</b>",
            "   Qolgani tovar kelganda to'lanadi.",
        ]
    lines.append("")
    if CARD_NUMBER:
        lines.append("Quyidagi kartaga o'tkazing:")
        lines.append(f"💳 <code>{html.escape(CARD_NUMBER)}</code>")
        if CARD_HOLDER:
            lines.append(f"👤 {html.escape(CARD_HOLDER)}")
        lines.append("")
        lines.append("To'lovdan so'ng <b>chek rasmini</b> shu yerga yuboring 📸")
    else:
        lines.append("⚠️ To'lov ma'lumotlari hali sozlanmagan — operator bog'lanadi.")

    await message.reply_text(
        "\n".join(lines), parse_mode="HTML", reply_markup=ReplyKeyboardRemove()
    )
    return ORDER_RECEIPT if CARD_NUMBER else ConversationHandler.END


async def handle_order_receipt(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    message = update.message
    if not (message.photo or message.document):
        await message.reply_text(
            "📸 Iltimos, to'lov chekining <b>rasmini</b> yuboring.\n"
            "Muammo bo'lsa /cancel yozing — operator bog'lanadi.",
            parse_mode="HTML",
        )
        return ORDER_RECEIPT

    order_no = context.user_data.get("order_no")
    product = context.user_data.get("order_product", {})
    variant = context.user_data.get("order_variant", "")
    file_id = message.photo[-1].file_id if message.photo else message.document.file_id
    order = store.mark_paid(order_no, file_id)

    await message.reply_text(
        f"✅ Chek qabul qilindi, rahmat!\n\n"
        f"📋 Buyurtma #{order_no}\n"
        "To'lov tekshirilgach siz bilan bog'lanamiz. 🙏",
    )

    user = update.effective_user
    caption = (
        f"🔔 <b>Yangi buyurtma #{order_no}</b> — to'lov cheki\n\n"
        f"🆔 Tovar: {product.get('id', '')} — {html.escape(product.get('title', '')[:55])}\n"
        f"📦 {html.escape(variant)} — {html.escape(order.get('price', '—') if order else '—')}\n"
        + (f"📏 Razmer: {html.escape(context.user_data['order_size'])}\n"
           if context.user_data.get("order_size") else "")
        + f"💳 Oldindan to'lov: {html.escape(context.user_data.get('prepay', '—'))}"
        + ("\n" if context.user_data.get("prepay_by_cost", True) else
           f" ⚠️ ({PREPAY_SHARE:.0%} — tannarx saqlanmagan)\n")
        + f"📞 {html.escape(order.get('phone', '—') if order else '—')}\n"
        + f"👤 {html.escape(user.full_name)}"
        + (f" (@{user.username})" if user.username else "")
        + f"\n🔗 {product.get('url', '')}"
    )
    keyboard = status_keyboard(order_no, user.id)
    for admin in admin_targets():
        try:
            if message.photo:
                await context.bot.send_photo(
                    chat_id=admin, photo=file_id, caption=caption,
                    parse_mode="HTML", reply_markup=keyboard,
                )
            else:
                await context.bot.send_document(
                    chat_id=admin, document=file_id, caption=caption,
                    parse_mode="HTML", reply_markup=keyboard,
                )
        except Exception as e:
            log.warning("adminga chek yuborilmadi (%s): %s", admin, e)

    context.user_data.clear()
    return ConversationHandler.END


# Buyurtma holatlari: kalit → (admin tugmasi, bazadagi holat, xaridorga xabar)
ORDER_STATUSES = {
    "tasdiq": (
        "✅ To'lov tasdiqlandi", "to'lov tasdiqlandi",
        "✅ To'lovingiz tasdiqlandi!\nTovar Poizon'dan buyurtma qilindi.",
    ),
    "yolda": (
        "🚚 Yo'lda", "yo'lda",
        "🚚 Buyurtmangiz yo'lga chiqdi!\nTaxminan 10–20 kun ichida yetib keladi.",
    ),
    "keldi": (
        "📦 Keldi", "keldi",
        "📦 Buyurtmangiz Toshkentga yetib keldi!\n"
        "Olib ketish uchun siz bilan bog'lanamiz.",
    ),
    "topshirildi": (
        "🎉 Topshirildi", "topshirildi",
        "🎉 Buyurtmangiz topshirildi. Xaridingiz muborak!\nYana kutib qolamiz 🙏",
    ),
    "bekor": (
        "❌ Bekor qilish", "bekor qilindi",
        "❌ Buyurtmangiz bekor qilindi.\nSavollar bo'lsa shu yerga yozing.",
    ),
}


def status_keyboard(order_no: int, customer_id: int | None = None) -> InlineKeyboardMarkup:
    keys = list(ORDER_STATUSES)
    rows = [
        [
            InlineKeyboardButton(
                ORDER_STATUSES[key][0], callback_data=f"st:{order_no}:{key}"
            )
            for key in keys[i : i + 2]
        ]
        for i in range(0, len(keys), 2)
    ]
    if customer_id:
        rows.append([InlineKeyboardButton(
            "✍️ Bot orqali javob berish", callback_data=f"rep:{customer_id}"
        )])
    return InlineKeyboardMarkup(rows)


def status_label(key: str) -> str:
    return ORDER_STATUSES[key][0]


async def expenses_note(order: dict, key: str) -> str:
    """Xarajatlar botiga (o'sha kompyuterda) buyurtma pullarini yozish; natija — admin xabari uchun."""
    try:
        product = store.get_product(order.get("product_id")) if order.get("product_id") else None
        res = await asyncio.to_thread(expenses_link.send, expenses_link.events(order, product, key))
    except Exception as e:  # noqa: BLE001 — buyurtma ishi muhimroq
        log.warning("xarajatlar boti: %s", e)
        return ""
    if res == "queued":
        return " · 💼 xarajatlar boti javob bermadi — navbatda, o'zi yetkaziladi"
    return "" if not res else " · 💼 xarajatlarga yozildi" if res == "ok" else f" · ⚠️ xarajatlar: {res}"


async def flush_expenses(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Har 5 daqiqada: xarajatlar boti o'chiq paytda navbatga tushgan buyurtma pullarini yetkazish."""
    try:
        await asyncio.to_thread(expenses_link.flush)
    except Exception as e:  # noqa: BLE001
        log.warning("xarajatlar navbati: %s", e)


async def handle_status_change(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin buyurtma holatini o'zgartirdi — xaridorga xabar yuboramiz."""
    query = update.callback_query
    _, order_no_text, key = query.data.split(":")
    order_no = int(order_no_text)
    label, status_text, buyer_text = ORDER_STATUSES[key]

    order = store.set_order_status(order_no, status_text)
    if not order:
        await query.answer("Buyurtma topilmadi", show_alert=True)
        return
    await query.answer(f"Holat: {label}")

    delivered = False
    if order.get("user_id"):
        try:
            await context.bot.send_message(
                chat_id=order["user_id"],
                text=f"📋 Buyurtma #{order_no}\n\n{buyer_text}",
            )
            delivered = True
        except Exception as e:
            log.warning("xaridorga xabar yetmadi (#%s): %s", order_no, e)

    if delivered:
        note = "xaridorga xabar yuborildi"
    elif not order.get("user_id") and order.get("phone"):
        # Saytdan berilgan va Telegram'ga ulanmagan buyurtma — mijoz holatni
        # saytda ko'radi, lekin muhim bosqichda qo'ng'iroq qilgan yaxshi
        note = f"🌐 sayt buyurtmasi — mijoz saytda ko'radi, kerak bo'lsa qo'ng'iroq: {order['phone']}"
    else:
        note = "⚠️ xaridorga xabar yetmadi"
    try:
        await query.edit_message_reply_markup(
            reply_markup=status_keyboard(order_no, order.get("user_id"))
        )
        await query.message.reply_text(f"#{order_no} → {label} · {note}{await expenses_note(order, key)}")
    except Exception:
        pass


# ---------- sayt buyurtmalari (api.py'dan, boshqa oqimdan keladi) ----------

def site_order_lines(order: dict, product: dict) -> list[str]:
    lines = [
        f"🆔 Tovar: {html.escape(str(order.get('product_id', '')))} — "
        f"{html.escape(product.get('title', '')[:55])}",
        f"📦 {html.escape(order.get('variant', ''))} — {html.escape(order.get('price') or '—')}",
    ]
    if order.get("size"):
        lines.append(f"📏 Razmer: {html.escape(order['size'])}")
    lines.append(f"💳 Oldindan to'lov: {html.escape(order.get('prepay') or '—')}")
    lines.append(f"📞 {html.escape(order.get('phone') or '—')}")
    lines.append(f"👤 {html.escape(order.get('name') or '—')}")
    if product.get("url"):
        lines.append(f"🔗 {html.escape(product['url'])}")
    return lines


async def notify_site_order(order: dict, product: dict) -> None:
    text = (
        f"🌐 <b>Saytdan yangi buyurtma #{order['no']}</b> — to'lov kutilmoqda\n\n"
        + "\n".join(site_order_lines(order, product))
    )
    if not product.get("base_prices"):
        text += (
            f"\n\n⚠️ Tannarx saqlanmagan — oldindan to'lov {PREPAY_SHARE:.0%} olinadi. "
            f"Tuzatish: /tannarx {html.escape(str(order.get('product_id', '')))}"
        )
    await notify_admins(SimpleNamespace(bot=APP.bot), text, status_keyboard(order["no"]))


PHOTO_TYPES = {"image/jpeg", "image/png", "image/webp"}
RECEIPT_EXT = {
    "image/png": "png", "image/webp": "webp", "image/heic": "heic",
    "image/heif": "heif", "application/pdf": "pdf",
}


async def _send_receipt(chat_id: int, media, as_photo: bool, filename: str, caption: str, keyboard):
    if as_photo:
        return await APP.bot.send_photo(
            chat_id=chat_id, photo=media, caption=caption,
            parse_mode="HTML", reply_markup=keyboard,
        )
    return await APP.bot.send_document(
        chat_id=chat_id, document=media, filename=filename, caption=caption,
        parse_mode="HTML", reply_markup=keyboard,
    )


async def send_site_receipt(order: dict, product: dict, data: bytes, content_type: str) -> str:
    """Saytdan yuklangan chekni adminlarga yuboradi va Telegram file_id'sini
    qaytaradi — buyurtmaga shu yoziladi (botdagi chek bilan bir xil)."""
    no = order["no"]
    caption = (
        f"🔔 <b>Buyurtma #{no}</b> — to'lov cheki (🌐 sayt)\n\n"
        + "\n".join(site_order_lines(order, product))
    )
    keyboard = status_keyboard(no, order.get("user_id"))
    filename = f"chek-{no}.{RECEIPT_EXT.get(content_type, 'jpg')}"
    as_photo = content_type in PHOTO_TYPES
    file_id = None

    for admin in admin_targets():
        # Birinchi adminga fayl yuklanadi, qolganlariga uning file_id'si
        media = file_id or data
        try:
            msg = await _send_receipt(admin, media, as_photo, filename, caption, keyboard)
        except BadRequest as e:
            if not (as_photo and not file_id):
                log.warning("adminga sayt cheki yuborilmadi (%s): %s", admin, e)
                continue
            # Telegram rasmni qabul qilmadi (juda katta/g'alati o'lcham) — hujjat qilib
            log.warning("chek rasm sifatida ketmadi (%s) — hujjat qilib yuboramiz", e)
            as_photo = False
            try:
                msg = await _send_receipt(admin, data, False, filename, caption, keyboard)
            except Exception as inner:
                log.warning("adminga sayt cheki yuborilmadi (%s): %s", admin, inner)
                continue
        except Exception as e:
            log.warning("adminga sayt cheki yuborilmadi (%s): %s", admin, e)
            continue
        if not file_id:
            file_id = msg.photo[-1].file_id if as_photo else msg.document.file_id

    if not file_id:
        raise RuntimeError("chek hech bir adminga yetmadi")
    return file_id


def _in_bot_loop(coro, timeout: float = 60):
    """Sayt API'si oqimidan botning event loop'ida bajaradi va natijani kutadi."""
    if not (APP and MAIN_LOOP):
        coro.close()
        raise RuntimeError("bot hali ishga tushmagan")
    return asyncio.run_coroutine_threadsafe(coro, MAIN_LOOP).result(timeout)


def site_hooks() -> api.Hooks:
    """Sayt API'si buyurtmani botdagi qoidalar bilan hisoblashi uchun."""
    return api.Hooks(
        bot_username=lambda: BOT_USERNAME,
        needs_size=needs_size,
        foot_guide=wants_foot_guide,
        clean_size=clean_size,
        prepay=prepay_for,
        order_created=lambda order, product: _in_bot_loop(notify_site_order(order, product)),
        receipt=lambda order, product, data, ctype: _in_bot_loop(
            send_site_receipt(order, product, data, ctype)
        ),
    )


async def orders_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_allowed(update):
        await deny(update)
        return

    orders = store.recent_orders(15)
    if not orders:
        await update.message.reply_text("Hozircha buyurtma yo'q.")
        return

    lines = [f"📋 Oxirgi {len(orders)} ta buyurtma:\n"]
    for order in orders:
        product = store.get_product(order["product_id"]) or {}
        when = order["created"].replace("T", " ")[5:16]
        mark = "✅" if order.get("receipt") else "⏳"
        source = "" if order.get("user_id") else " · 🌐 sayt"
        lines.append(
            f"{mark} <b>#{order['no']}</b> · {when} · {html.escape(order.get('status', ''))}{source}\n"
            f"🆔 {order['product_id']} {html.escape(product.get('title', '')[:40])}\n"
            f"📦 {html.escape(order['variant'])} — {html.escape(order.get('price', '—'))}"
            f" · 💳 {html.escape(order.get('prepay', '—'))}\n"
            + (f"📏 Razmer: {html.escape(order['size'])}\n" if order.get("size") else "")
            + f"📞 {html.escape(order['phone'])}"
            + (f" · 👤 {html.escape(order['name'])}" if order.get("name") else "") + "\n"
        )
    await update.message.reply_text("\n".join(lines), parse_mode="HTML")


async def handle_link(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not is_allowed(update):
        await deny(update)
        return ConversationHandler.END

    text = update.message.text.strip()
    url = extract_poizon_url(text)
    is_pdd = False
    if not url:
        url = pdd_api.extract_pdd_url(text)
        is_pdd = bool(url)
    if not url:
        await update.message.reply_text(
            "Bu Poizon (Dewu) yoki Pinduoduo linkiga o'xshamayapti. Iltimos, to'g'ri "
            "link yuboring (butun 'ulashish' xabarini yuborsangiz ham bo'ladi)."
        )
        return ConversationHandler.END
    if is_pdd and not pdd_api.is_configured():
        await update.message.reply_text(
            "Pinduoduo linklari uchun Duoduo Jinbao API sozlanmagan.\n"
            "config.json'ga pdd_client_id, pdd_client_secret va pdd_pid qo'shing."
        )
        return ConversationHandler.END

    context.user_data["source_url"] = url
    msg = await update.message.reply_text("⏳ Sahifadan ma'lumot olinmoqda...")
    # Playwright'ning sync API'si asyncio tsikli ichida ishlamaydi —
    # shuning uchun alohida thread'da ishga tushiramiz.
    fetcher = pdd_api.fetch_product if is_pdd else fetch_product
    product = await asyncio.to_thread(fetcher, url, MAX_IMAGES)

    if not product.ok:
        await msg.edit_text(
            "❌ Ma'lumot topilmadi yoki sahifa ochilmadi.\n"
            f"Xato: {product.error or 'aniqlanmagan'}\n"
            "Boshqa link bilan urinib ko'ring."
        )
        return ConversationHandler.END

    context.user_data["product"] = {
        "title": product.title,
        "images": product.images,
        "specs": product.specs,
    }

    summary = [f"✅ Topildi: {product.title or '(sarlavha topilmadi)'}"]
    summary.append(f"🖼 Rasmlar: {len(product.images)} ta")
    summary.append(f"📋 Xarakteristika: {len(product.specs)} ta band" if product.specs else "📋 Xarakteristika: topilmadi")
    summary.append("")

    rate, rate_date = await asyncio.to_thread(fetch_cny_rate)
    context.user_data["rate"] = rate
    context.user_data["variants"] = detect_variants(product.title, product.title_zh)
    variants = context.user_data["variants"]

    # Poizon sahifada haqiqiy sotuv narxini ko'rsatmaydi ("¥ --" — faqat
    # ilovada ko'rinadi). 发售价格 esa rasmiy chiqarish narxi, ya'ni biz
    # to'laydigan narx emas — shuning uchun narxni adminning o'zi kiritadi.
    if product.price_cny and is_pdd:
        summary.append(f"🏷 Pinduoduo guruh narxi: {product.price_cny} (eng arzon variant)")
    elif product.price_cny:
        summary.append(
            f"ℹ️ Rasmiy chiqarish narxi: {product.price_cny} "
            "(bu Poizon sotuv narxi emas)"
        )
    summary.append(f"💱 Kurs ({rate_date}): 1 ¥ = {rate:,.2f} so'm".replace(",", " "))
    summary.append("")

    flight, status = await asyncio.to_thread(pick_flight, "Avto Kargo")
    if status == "ok":
        context.user_data["arrival"] = (
            f"{flight['arrival_from'].strftime('%d.%m')}–"
            f"{flight['arrival_to'].strftime('%d.%m.%Y')}"
        )
        summary.append(
            f"🛫 Reys: {flight['code']} (oxirgi qadoqlash "
            f"{flight['last_packing'].strftime('%d.%m')}) → kelish "
            f"{context.user_data['arrival']}"
        )
    elif status == "ulgurmaydi":
        summary.append(
            f"🛫 Yaqin reysga ulgurmaydi ({WAREHOUSE_BUFFER_DAYS} kun kerak)"
        )
    if is_liquid_product(product):
        summary.append("🚚 Avto Kargo (atir aviada olinmaydi)")
    summary.append("")

    # Link bilan bitta xabarda narx ham yuborilgan bo'lishi mumkin:
    # oxirgi qatorda faqat sonlar bo'lsa — bu narxlar
    tail = update.message.text.strip().splitlines()[-1].strip()
    if variants and re.fullmatch(r"[\d\s,.]+", tail):
        prefilled = parse_prices_text(tail, variants)
        if prefilled:
            await msg.edit_text("\n".join(summary))
            return await compute_costs_and_ask_markup(update, context, prefilled)

    if len(variants) > 1:
        sizes = ", ".join(f"{v:g}ml" for v in variants)
        summary.append(f"📦 {len(variants)} xil hajm topildi: {sizes}")
        summary.append("")
        summary.append("👇 Ilovada narxlarni ko'rib, shu yerga yozing:")
        summary.append(f"hajmlar tartibida — {' '.join(['770'] * len(variants))}")
    else:
        summary.append("👇 Ilovada narxni ko'rib, shu yerga yozing (masalan: 770):")

    # Telefonda bosilganda Dewu ilovasi shu mahsulotda ochiladi
    keyboard = InlineKeyboardMarkup(
        [[InlineKeyboardButton(
            "📱 Pinduoduo ilovasida ochish" if is_pdd else "📱 Poizon ilovasida ochish", url=url
        )]]
    )
    await msg.edit_text("\n".join(summary), reply_markup=keyboard)

    if WEBAPP_URL:
        await update.message.reply_text(
            "yoki quyidagi tugma orqali ochiladigan ilovada to'ldiring 👇",
            reply_markup=ReplyKeyboardMarkup(
                [[KeyboardButton(
                    "🧮 Narxlarni hisoblash",
                    web_app=WebAppInfo(url=build_webapp_url(product, context, url)),
                )]],
                resize_keyboard=True,
            ),
        )
    return WAITING_CNY_PRICES


def build_variant_list(product, context: ContextTypes.DEFAULT_TYPE) -> list[dict]:
    """Mini App uchun variantlar: nomi va (bilsak) vazni.

    Atirda hajm (ml) sarlavhadan topiladi. Krossovka/kiyimda esa variant
    topilmaydi — u holda bitta umumiy narx qatori bo'ladi.
    """
    sizes = context.user_data.get("variants") or []
    if sizes:
        return [
            {
                "label": f"{size:g} ml",
                "weightKg": round((size + PACKAGING_OVERHEAD_G) / 1000, 3),
            }
            for size in sizes
        ]

    weight_kg, _ = estimate_weight(product.title, product.specs)
    return [{"label": "Narx", "weightKg": weight_kg}]


def build_webapp_url(product, context: ContextTypes.DEFAULT_TYPE, source_url: str = "") -> str:
    """Mahsulot ma'lumotini Mini App manziliga joylaydi."""
    payload = {
        "productUrl": source_url,
        "title": product.title,
        "variants": build_variant_list(product, context),
        "rate": context.user_data.get("rate", FALLBACK_CNY_RATE),
        "kargoRate": AVTO_KARGO_RATE,
        "arrival": context.user_data.get("arrival", ""),
        "specs": product.specs,
        "channel": CHANNEL,
        "brand": BRAND_LABEL,
    }
    # Telegram URL'ning "#" qismini o'zi ishlatadi (tgWebAppData) — shuning
    # uchun ma'lumot query orqali, URL-xavfsiz base64 ko'rinishida uzatiladi.
    encoded = base64.urlsafe_b64encode(
        json.dumps(payload, ensure_ascii=False).encode("utf-8")
    ).decode().rstrip("=")
    separator = "&" if "?" in WEBAPP_URL else "?"
    return f"{WEBAPP_URL}{separator}d={encoded}"


async def handle_webapp_data(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Mini App'dan kelgan tayyor narxlar."""
    try:
        data = json.loads(update.message.web_app_data.data)
    except Exception as e:
        log.warning("web_app_data o'qilmadi: %s", e)
        await update.message.reply_text("Ilovadan kelgan ma'lumot buzuq. Qaytadan urinib ko'ring.")
        return WAITING_CNY_PRICES

    product = context.user_data.get("product", {})
    if data.get("title"):
        product["title"] = data["title"]
    # Ilovada tayyorlangan (va kerak bo'lsa tahrirlangan) post matni
    if data.get("caption"):
        context.user_data["custom_caption"] = data["caption"]
    # Tannarx (yetkazib berish va ustamasiz) — oldindan to'lov uchun
    context.user_data["base_prices"] = data.get("base", {})

    await update.message.reply_text(
        f"✅ Ilovadan qabul qilindi (ustama: {data.get('markup', '—')})",
        reply_markup=ReplyKeyboardRemove(),
    )
    return await send_preview(update, context, data.get("prices", {}))


async def compute_costs_and_ask_markup(
    update: Update, context: ContextTypes.DEFAULT_TYPE, prices_cny: dict[float, float]
) -> int:
    """Har bir hajm uchun tannarx + o'z vazniga qarab yetkazib berishni hisoblaydi."""
    rate = context.user_data.get("rate", FALLBACK_CNY_RATE)
    costs: dict[str, dict] = {}
    lines = []
    for size, cny in prices_cny.items():
        label = f"{size:g} ml" if size else "Narx"
        base = cny * rate
        weight = (size + PACKAGING_OVERHEAD_G) / 1000 if size else None
        delivery = weight * AVTO_KARGO_RATE if weight else None
        costs[label] = {"base": base, "delivery": delivery, "weight": weight}
        if weight:
            lines.append(
                f"🧴 <b>{label}</b> — ¥{cny:g} → {format_uzs(base)}\n"
                f"    📦 ~{weight:.2f} kg · 🚚 {format_uzs(delivery)} "
                f"= {format_uzs(base + delivery)}"
            )
        else:
            lines.append(f"🧴 <b>{label}</b> — ¥{cny:g} → {format_uzs(base)}")

    context.user_data["costs"] = costs
    await update.message.reply_text("\n".join(lines), parse_mode="HTML")

    if all(c["delivery"] is not None for c in costs.values()):
        await update.message.reply_text("Endi ustama qancha? (masalan: 20% yoki 300000)")
        return WAITING_MARKUP

    await update.message.reply_text(
        "Vaznni aniqlay olmadim. Yetkazib berish narxi qancha? (masalan: 150000)"
    )
    return WAITING_DELIVERY


def parse_prices_text(text: str, variants: list[float]) -> dict[float, float] | None:
    """"570 770 970" yoki "50=570, 100=770" → {hajm: narx}. Topilmasa None."""
    entered = {float(s): float(p) for s, p in VARIANT_PRICE_RE.findall(text)}
    if not entered:
        numbers = [float(n) for n in re.findall(r"\d+(?:\.\d+)?", text)]
        if len(numbers) == len(variants):
            entered = dict(zip(variants, numbers))
    missing = [v for v in variants if v not in entered]
    return None if missing else {v: entered[v] for v in variants}


async def handle_cny_prices(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    variants = context.user_data.get("variants", [])
    text = update.message.text

    if len(variants) > 1:
        prices_cny = parse_prices_text(text, variants)
        if prices_cny is None:
            example_ordered = " ".join(["770"] * len(variants))
            example_exact = ", ".join(f"{v:g}=770" for v in variants)
            await update.message.reply_text(
                "Narxlarni tushunmadim.\n"
                f"Hajmlar tartibida: {example_ordered}\n"
                f"yoki aniq: {example_exact}"
            )
            return WAITING_CNY_PRICES
    else:
        price = parse_amount(text)
        if price is None:
            await update.message.reply_text("Narxni tushunmadim. Masalan: 770")
            return WAITING_CNY_PRICES
        prices_cny = {variants[0] if variants else 0.0: price}

    return await compute_costs_and_ask_markup(update, context, prices_cny)


async def handle_delivery(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Vazn aniqlanmagan hollarda — bitta yetkazib berish narxi hammasiga."""
    delivery = parse_amount(update.message.text)
    if delivery is None:
        await update.message.reply_text(
            "Yetkazib berish narxini tushunmadim. Masalan: 150000"
        )
        return WAITING_DELIVERY

    costs = context.user_data.get("costs", {})
    for cost in costs.values():
        cost["delivery"] = delivery

    lines = [f"🚚 Yetkazib berish: {format_uzs(delivery)}", ""]
    for label, cost in costs.items():
        lines.append(f"🧴 {label}: jami xarajat {format_uzs(cost['base'] + delivery)}")
    lines.append("")
    lines.append("Endi ustama qancha? (masalan: 20% yoki 300000)")

    await update.message.reply_text("\n".join(lines))
    return WAITING_MARKUP


async def send_preview(
    update: Update, context: ContextTypes.DEFAULT_TYPE, prices: dict[str, str]
) -> int:
    """Tayyor postni tasdiq uchun ko'rsatadi."""
    context.user_data["prices"] = prices
    product = context.user_data.get("product", {})

    # Tovar raqami shu yerda ajratiladi — post ko'rinishida ham ko'rinsin
    if not context.user_data.get("product_id"):
        context.user_data["product_id"] = store.next_product_id()

    caption = with_order_footer(
        build_caption(
            product.get("title", ""),
            product.get("specs", {}),
            prices,
        ),
        context.user_data["product_id"],
    )
    images = product.get("images", [])

    try:
        await send_product_post(
            send_photo=lambda b, c: update.message.reply_photo(b, caption=c, parse_mode="HTML"),
            send_media_group=lambda media: update.message.reply_media_group(media=media),
            send_text=lambda t: update.message.reply_text(t, parse_mode="HTML"),
            images=images,
            caption=caption,
        )
    except Exception as e:
        log.warning("preview send failed: %s", e)
        await update.message.reply_text(caption)

    # Boshida hamma rasm tanlangan bo'ladi
    context.user_data["selected"] = set(range(len(images)))

    await update.message.reply_text(
        f"Rasmlar yuqorida tartib bo'yicha ({len(images)} ta).\n"
        "Keraksizlarini o'chirib, keyin kanalga yuboring:",
        reply_markup=build_confirm_keyboard(len(images), context.user_data["selected"]),
    )
    return WAITING_CONFIRM


def build_confirm_keyboard(total: int, selected: set[int]) -> InlineKeyboardMarkup:
    """Rasm raqamlari (belgilangan/belgilanmagan) va tasdiq tugmalari."""
    rows, row = [], []
    for i in range(total):
        mark = "✅" if i in selected else "⬜️"
        row.append(InlineKeyboardButton(f"{mark}{i + 1}", callback_data=f"img:{i}"))
        if len(row) == 5:
            rows.append(row)
            row = []
    if row:
        rows.append(row)

    if total:
        rows.append([
            InlineKeyboardButton("Hammasi", callback_data="pick:all"),
            InlineKeyboardButton("Hech qaysi", callback_data="pick:none"),
        ])
    rows.append([
        InlineKeyboardButton("✏️ Matnni tahrirlash", callback_data="edit"),
        InlineKeyboardButton(f"✅ Yuborish ({len(selected)})", callback_data="confirm"),
    ])
    rows.append([InlineKeyboardButton("❌ Bekor qilish", callback_data="cancel")])
    return InlineKeyboardMarkup(rows)


def current_caption(context: ContextTypes.DEFAULT_TYPE) -> str:
    """Tahrirlangan matn bo'lsa o'sha, bo'lmasa avtomatik yig'ilgani.

    Tovar raqami va buyurtma havolasi doim oxiriga qo'shiladi — hatto
    matn qo'lda tahrirlangan bo'lsa ham (aks holda xaridor buyurtma
    bera olmay qoladi).
    """
    product_id = context.user_data.get("product_id", "")
    custom = context.user_data.get("custom_caption")
    if custom:
        body = custom.split("\n\n🆔 Tovar raqami:")[0]  # eski footerni takrorlamaymiz
    else:
        product = context.user_data.get("product", {})
        body = build_caption(
            product.get("title", ""),
            product.get("specs", {}),
            context.user_data.get("prices", {}),
        )
    return with_order_footer(body, product_id) if product_id else body


async def handle_edit_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Foydalanuvchi yuborgan matn postning yangi matni bo'ladi."""
    context.user_data["custom_caption"] = update.message.text
    images = context.user_data.get("product", {}).get("images", [])
    selected = context.user_data.get("selected", set(range(len(images))))

    await update.message.reply_text("✏️ Matn yangilandi. Yangi ko'rinishi:")
    try:
        await update.message.reply_text(update.message.text, parse_mode="HTML")
    except Exception:
        await update.message.reply_text(update.message.text)

    await update.message.reply_text(
        "Shu holida yuborilsinmi?",
        reply_markup=build_confirm_keyboard(len(images), selected),
    )
    return WAITING_CONFIRM


async def handle_markup(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    costs = context.user_data.get("costs", {})

    # Ustama har bir hajmning jami xarajatiga (tannarx + yetkazib berish) qo'llanadi
    finals: dict[str, str] = {}
    # Tannarx — oldindan to'lov shu summada so'raladi
    bases: dict[str, str] = {}
    # Kargo (yetkazib berish) — xarajatlar botida buyurtma foydasini hisoblash uchun
    cargos: dict[str, str] = {}
    report = []
    for label, cost in costs.items():
        total = cost["base"] + (cost["delivery"] or 0.0)
        final = apply_markup(total, update.message.text)
        if final is None:
            await update.message.reply_text(
                "Ustamani tushunmadim. Masalan: 20%  yoki  300000"
            )
            return WAITING_MARKUP
        finals[label] = format_uzs(final)
        bases[label] = format_uzs(cost["base"])
        if cost["delivery"]:
            cargos[label] = format_uzs(cost["delivery"])
        report.append(
            f"🧴 {label}: {format_uzs(cost['base'])} + "
            f"{format_uzs(cost['delivery'] or 0)} → 💰 {format_uzs(final)}"
        )

    context.user_data["base_prices"] = bases
    context.user_data["cargo_prices"] = cargos
    await update.message.reply_text(
        f"➕ Ustama: {update.message.text.strip()}\n\n" + "\n".join(report)
    )
    return await send_preview(update, context, finals)


async def handle_confirm(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()

    if query.data == "cancel":
        await query.edit_message_text("Bekor qilindi.")
        context.user_data.clear()
        return ConversationHandler.END

    product = context.user_data.get("product", {})
    all_images = product.get("images", [])
    selected = context.user_data.setdefault("selected", set(range(len(all_images))))

    if query.data == "edit":
        await query.edit_message_text(
            "✏️ Quyidagi matnni nusxalab, tahrirlab menga qaytaring.\n"
            "(qalin yozuv uchun <b>...</b> ishlatishingiz mumkin)",
            parse_mode="HTML",
        )
        await query.message.reply_text(current_caption(context))
        return WAITING_EDIT

    # Rasm tanlash tugmalari — yuborilmaydi, faqat belgilashni yangilaydi
    if query.data.startswith("img:") or query.data.startswith("pick:"):
        if query.data == "pick:all":
            selected = set(range(len(all_images)))
        elif query.data == "pick:none":
            selected = set()
        else:
            index = int(query.data.split(":")[1])
            selected.symmetric_difference_update({index})
        context.user_data["selected"] = selected
        await query.edit_message_reply_markup(
            reply_markup=build_confirm_keyboard(len(all_images), selected)
        )
        return WAITING_CONFIRM

    caption = current_caption(context)
    images = [img for i, img in enumerate(all_images) if i in selected]

    async def post_to_channel(mode: str | None):
        return await send_product_post(
            send_photo=lambda b, c: context.bot.send_photo(
                chat_id=CHANNEL, photo=b, caption=c, parse_mode=mode
            ),
            send_media_group=lambda media: context.bot.send_media_group(chat_id=CHANNEL, media=media),
            send_text=lambda t: context.bot.send_message(chat_id=CHANNEL, text=t, parse_mode=mode),
            images=images,
            caption=caption,
        )

    try:
        try:
            sent = await post_to_channel("HTML")
        except BadRequest as e:
            # Tahrirlangan matnda "<" yoki "&" bo'lsa HTML rejimi xato beradi —
            # bunday holda oddiy matn sifatida yuboramiz
            log.warning("HTML rejimida yuborilmadi (%s), oddiy matn bilan urinamiz", e)
            sent = await post_to_channel(None)

        product_id = context.user_data.get("product_id", "")
        if product_id:
            store.save_product(
                product_id=product_id,
                url=context.user_data.get("source_url", ""),
                title=product.get("title", ""),
                prices=context.user_data.get("prices", {}),
                base_prices=context.user_data.get("base_prices", {}),
                cargo_prices=context.user_data.get("cargo_prices", {}),
                arrival=context.user_data.get("arrival", ""),
                caption=caption,
                message_ids=[m.message_id for m in sent if m],
                images=photo_ids(sent),
            )
        await query.edit_message_text(
            f"✅ Kanalga yuborildi: {CHANNEL} ({len(images)} ta rasm)\n"
            f"🆔 Tovar raqami: {product_id}"
        )
    except Exception as e:
        log.exception("channel send failed")
        await query.edit_message_text(f"❌ Kanalga yuborishda xato: {e}")

    context.user_data.clear()
    return ConversationHandler.END


async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data.clear()
    await update.message.reply_text("Bekor qilindi.")
    return ConversationHandler.END


async def products_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/tovarlar — joylangan tovarlar ro'yxati."""
    if not is_allowed(update):
        await deny(update)
        return

    products = store.list_products(20)
    if not products:
        await update.message.reply_text("Hozircha tovar yo'q.")
        return

    lines = [f"🛍 Oxirgi {len(products)} ta tovar:\n"]
    missing_cost = 0
    for product in products:
        # Tannarxi yo'q tovarda oldindan to'lov ulush bilan olinadi va
        # Poizon'ga to'lanadigan pulni qoplamaydi — ko'rinib tursin
        mark = "" if product.get("base_prices") else " ⚠️"
        if mark:
            missing_cost += 1
        lines.append(
            f"🆔 <b>{product['id']}</b>{mark} · {product['created'][5:10]}\n"
            f"{html.escape(product.get('title', '')[:45])}\n"
            f"{' · '.join(product.get('prices', {}).values()) or '—'}\n"
        )
    if missing_cost:
        lines.append(
            f"⚠️ {missing_cost} ta tovarda tannarx yo'q — oldindan to'lov "
            f"{PREPAY_SHARE:.0%} olinadi va tannarxni qoplamasligi mumkin.\n"
            "Tuzatish: /tannarx 101\n"
        )
    no_images = sum(1 for p in products if not p.get("images") and p.get("message_ids"))
    if no_images:
        lines.append(f"🖼 {no_images} ta tovar rasmi saytda yo'q — tiklash: /rasmlar\n")
    lines.append("O'chirish: /ochirish 101")
    lines.append("Matnni tahrirlash: /tahrirlash 101")
    lines.append("Tannarx kiritish: /tannarx 101")
    await update.message.reply_text("\n".join(lines), parse_mode="HTML")


async def backfill_images_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/rasmlar — sayt uchun eski tovarlarning rasm file_id'larini tiklaydi.

    Rasmlar avval saqlanmagan — ular faqat kanal postida bor. Bot kanal
    xabarini o'qiy olmaydi, lekin uni forward qilganda qaytgan xabarda rasm
    bo'ladi. Shuning uchun har bir postni shu chatga ovozsiz forward qilib,
    file_id'ni olamiz va nusxani darhol o'chiramiz.
    """
    if not is_allowed(update):
        await deny(update)
        return

    chat_id = update.effective_chat.id
    products = [
        p for p in store.list_products(None)
        if not p.get("images") and p.get("message_ids")
    ]
    if not products:
        await update.message.reply_text("✅ Hamma tovarning rasmlari saqlangan.")
        return

    status = await update.message.reply_text(f"🖼 {len(products)} ta tovar tekshirilmoqda...")
    fixed, missing = 0, []
    for product in products:
        ids: list[str] = []
        for message_id in product["message_ids"]:
            try:
                copy = await context.bot.forward_message(
                    chat_id=chat_id, from_chat_id=CHANNEL,
                    message_id=message_id, disable_notification=True,
                )
            except Exception as e:
                log.warning("post %s forward qilinmadi: %s", message_id, e)
                continue
            ids += photo_ids([copy])
            try:
                await copy.delete()
            except Exception:
                pass
        if ids:
            store.update_product(product["id"], images=ids)
            fixed += 1
        else:
            missing.append(product["id"])

    text = f"✅ {fixed} ta tovarning rasmlari tiklandi — endi saytda ko'rinadi."
    if missing:
        text += (
            f"\n⚠️ Rasm topilmadi: {', '.join(missing)} "
            "(post kanaldan o'chirilgan yoki rasmsiz)."
        )
    await status.edit_text(text)


async def delete_product_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/ochirish 101 — kanaldagi postni va yozuvni o'chiradi."""
    if not is_allowed(update):
        await deny(update)
        return
    if not context.args:
        await update.message.reply_text("Qaysi tovar? Masalan: /ochirish 101")
        return

    product_id = context.args[0].lstrip("#")
    product = store.get_product(product_id)
    if not product:
        await update.message.reply_text(f"🆔 {product_id} topilmadi.")
        return

    await update.message.reply_text(
        f"🆔 <b>{product_id}</b> — {html.escape(product.get('title', '')[:60])}\n\n"
        "Kanaldagi post ham o'chiriladi. Davom etamizmi?",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup([[
            InlineKeyboardButton("🗑 Ha, o'chirilsin", callback_data=f"del:{product_id}"),
            InlineKeyboardButton("❌ Yo'q", callback_data="del:cancel"),
        ]]),
    )


async def handle_delete_confirm(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()

    product_id = query.data.split(":", 1)[1]
    if product_id == "cancel":
        await query.edit_message_text("Bekor qilindi.")
        return

    product = store.get_product(product_id)
    if not product:
        await query.edit_message_text(f"🆔 {product_id} topilmadi.")
        return

    removed, failed = 0, 0
    for message_id in product.get("message_ids", []):
        try:
            await context.bot.delete_message(chat_id=CHANNEL, message_id=message_id)
            removed += 1
        except Exception as e:
            failed += 1
            log.warning("kanaldagi post o'chmadi (%s): %s", message_id, e)

    store.delete_product(product_id)
    note = f"Kanaldan {removed} ta xabar o'chirildi."
    if failed:
        note += (
            f"\n⚠️ {failed} tasi o'chmadi — Telegram botga 48 soatdan eski "
            "xabarlarni o'chirishga ruxsat bermaydi, ularni qo'lda o'chiring."
        )
    await query.edit_message_text(f"🗑 🆔 {product_id} o'chirildi.\n{note}")


async def edit_product_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """/tahrirlash 101 — kanaldagi post matnini o'zgartirish."""
    if not is_allowed(update):
        await deny(update)
        return ConversationHandler.END
    if not context.args:
        await update.message.reply_text("Qaysi tovar? Masalan: /tahrirlash 101")
        return ConversationHandler.END

    product_id = context.args[0].lstrip("#")
    product = store.get_product(product_id)
    if not product:
        await update.message.reply_text(f"🆔 {product_id} topilmadi.")
        return ConversationHandler.END
    if not product.get("message_ids"):
        await update.message.reply_text(
            f"🆔 {product_id} uchun kanaldagi post raqami saqlanmagan "
            "(eski tovar) — matnni o'zgartira olmayman."
        )
        return ConversationHandler.END

    context.user_data["edit_product_id"] = product_id
    await update.message.reply_text(
        "✏️ Quyidagi matnni nusxalab, tahrirlab menga qaytaring.\n"
        "Bekor qilish: /cancel"
    )
    await update.message.reply_text(product.get("caption", ""))
    return PRODUCT_EDIT


async def handle_product_edit(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    product_id = context.user_data.get("edit_product_id")
    product = store.get_product(product_id) if product_id else None
    if not product:
        await update.message.reply_text("Tovar topilmadi.")
        return ConversationHandler.END

    new_caption = update.message.text
    message_id = product["message_ids"][0]  # caption albomning birinchi rasmida

    async def apply(mode: str | None):
        await context.bot.edit_message_caption(
            chat_id=CHANNEL, message_id=message_id,
            caption=new_caption, parse_mode=mode,
        )

    try:
        try:
            await apply("HTML")
        except BadRequest as e:
            if "no text in the message" in str(e).lower():
                await context.bot.edit_message_text(
                    chat_id=CHANNEL, message_id=message_id,
                    text=new_caption, parse_mode="HTML",
                )
            else:
                log.warning("HTML bilan tahrirlanmadi (%s), oddiy matn", e)
                await apply(None)
        store.update_product(product_id, caption=new_caption)
        await update.message.reply_text(f"✅ 🆔 {product_id} matni yangilandi.")
    except Exception as e:
        log.exception("post tahrirlanmadi")
        await update.message.reply_text(
            f"❌ Tahrirlab bo'lmadi: {e}\n"
            "(Telegram 48 soatdan eski postlarni tahrirlashga ruxsat bermasligi mumkin)"
        )

    context.user_data.clear()
    return ConversationHandler.END


def abandon_stage(data: dict) -> str:
    """Mijoz qaysi bosqichda to'xtaganini aniqlaydi."""
    if data.get("order_no"):
        return "to'lov cheki yuborilmadi"
    if data.get("order_variant"):
        if needs_size(data.get("order_product", {})) and not data.get("order_size"):
            return "razmer kiritilmadi"
        return "telefon raqami qoldirilmadi"
    return "variant tanlanmadi"


async def notify_abandoned(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Buyurtmani boshlab tugatmagan mijoz haqida adminga xabar."""
    data = context.user_data
    if not data.get("order_product"):
        return  # tovargacha ham yetmagan — xabar qilishga arzimaydi

    order_no = data.get("order_no")
    user = update.effective_user

    lines = ["⚠️ <b>Tugallanmagan buyurtma</b>", ""]
    lines += product_summary(context)
    if order_no:
        lines.append(
            f"📋 Buyurtma #{order_no} · 💳 oldindan to'lov "
            f"{html.escape(data.get('prepay', '—'))}"
        )
    lines.append(f"👤 {customer_line(user)}")
    if data.get("phone"):
        lines.append(f"📞 {html.escape(data['phone'])}")
    lines.append("")
    lines.append(
        f"⏳ To'xtagan joyi: <b>{abandon_stage(data)}</b> "
        f"({ORDER_TIMEOUT_MINUTES} daqiqa javob bo'lmadi)"
    )

    if order_no:
        try:
            store.set_order_status(order_no, "tugallanmagan")
        except Exception as e:
            log.warning("buyurtma holati yangilanmadi (#%s): %s", order_no, e)

    await notify_admins(context, "\n".join(lines), reply_button(user))


# Botning «➕ Ustama» hisoboti:
#   🧴 50 ml: 1 003 000 so'm + 25 000 so'm → 💰 1 131 000 so'm
# Admin shu xabarni botga qayta yuborsa, tannarx shundan o'qiladi.
COST_LINE_RE = re.compile(
    r"🧴\s*(?P<label>[^:\n]+):\s*"
    r"(?P<base>[\d\s]+?)\s*so'm\s*\+\s*"
    r"[\d\s]+?\s*so'm\s*→\s*💰\s*"
    r"(?P<final>[\d\s]+?)\s*so'm"
)


def parse_cost_report(text: str) -> tuple[dict[str, str], dict[str, str]] | None:
    """Hisobotdan (tannarxlar, yakuniy narxlar). Topilmasa None."""
    bases, finals = {}, {}
    for match in COST_LINE_RE.finditer(text or ""):
        label = match.group("label").strip()
        bases[label] = f"{match.group('base').strip()} so'm"
        finals[label] = f"{match.group('final').strip()} so'm"
    return (bases, finals) if bases else None


def _price_key(prices: dict | None) -> tuple:
    """Narxlar lug'atidan solishtirish uchun barqaror kalit."""
    return tuple(sorted(
        (str(k).strip(), str(v).strip()) for k, v in (prices or {}).items()
    ))


def price_index(products: list[dict] | None = None) -> dict[tuple, dict]:
    """{narxlar kaliti: tovar} — hisobotni tovarga bog'lash uchun."""
    products = store.list_products(200) if products is None else products
    return {_price_key(p.get("prices")): p for p in products}


def find_product_by_prices(
    finals: dict[str, str], index: dict[tuple, dict] | None = None
) -> dict | None:
    """Yakuniy narxlari aynan mos keladigan tovarni topadi."""
    index = price_index() if index is None else index
    return index.get(_price_key(finals))


def export_text(message: dict) -> str:
    """Telegram eksportidagi xabar matni.

    "text" ba'zan oddiy satr, ba'zan qismlar ro'yxati bo'ladi (qalin yozuv,
    havola va hokazo alohida bo'lak sifatida keladi) — hammasini birlashtiramiz.
    """
    text = message.get("text", "")
    if isinstance(text, str):
        return text
    if isinstance(text, list):
        parts = []
        for item in text:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                parts.append(str(item.get("text", "")))
        return "".join(parts)
    return ""


EXPORT_HELP = (
    "Telegram Desktop'da shu chatni oching → yuqoridagi ⋮ → "
    "«Export chat history» → Format: <b>JSON</b>, «Photos» va boshqa "
    "media belgisini olib tashlang → Export.\n"
    "Chiqqan <code>result.json</code> faylini shu yerga yuboring."
)


async def handle_chat_export(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Telegram chat eksporti — hamma eski hisobotdan tannarx yig'ib olinadi."""
    if not is_allowed(update):
        await deny(update)
        return

    document = update.message.document
    if document.file_size and document.file_size > 19 * 1024 * 1024:
        await update.message.reply_text(
            "❌ Fayl juda katta (bot 20 MB gacha ola oladi).\n"
            "Eksportda mediani o'chirib, faqat matnni chiqaring."
        )
        return

    msg = await update.message.reply_text("⏳ Fayl o'qilmoqda...")
    try:
        file = await context.bot.get_file(document.file_id)
        raw = bytes(await file.download_as_bytearray())
        data = json.loads(raw.decode("utf-8"))
    except Exception as e:
        log.warning("eksport o'qilmadi: %s", e)
        await msg.edit_text(f"❌ Faylni o'qib bo'lmadi: {e}")
        return

    messages = data.get("messages") if isinstance(data, dict) else None
    if not messages:
        await msg.edit_text(
            "Bu faylda xabarlar topilmadi.\n\n" + EXPORT_HELP, parse_mode="HTML"
        )
        return

    index = price_index()
    found: dict[str, dict] = {}   # keyingi hisobot oldingisini almashtiradi
    unmatched = 0
    for message in messages:
        parsed = parse_cost_report(export_text(message))
        if not parsed:
            continue
        bases, finals = parsed
        product = find_product_by_prices(finals, index)
        if not product:
            unmatched += 1
            continue
        found[str(product["id"])] = bases

    for product_id, bases in found.items():
        store.update_product(product_id, base_prices=bases)

    lines = [f"📄 {len(messages)} ta xabar ko'rildi.", ""]
    if found:
        lines.append(f"✅ <b>{len(found)} ta tovarga tannarx yozildi:</b>")
        lines.append(html.escape(", ".join(sorted(found, key=str))))
    else:
        lines.append("Tannarx hisoboti topilmadi.")
    if unmatched:
        lines.append("")
        lines.append(
            f"⚠️ {unmatched} ta hisobot hech bir tovarga mos kelmadi "
            "(tovar o'chirilgan yoki narxi keyin tahrirlangan)."
        )

    # Hali ham tannarxsiz qolganlar — ularni qo'lda kiritish kerak
    left = [
        str(p["id"]) for p in store.list_products(200) if not p.get("base_prices")
    ]
    if left:
        lines.append("")
        lines.append(f"ℹ️ {len(left)} ta tovarda tannarx hali yo'q:")
        lines.append(html.escape(", ".join(left[:40])))
        lines.append("Ularni qo'lda kiriting: /tannarx 101")

    await msg.edit_text("\n".join(lines)[:4000], parse_mode="HTML")


async def handle_cost_report(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin eski «➕ Ustama» hisobotini qayta yubordi — tannarxni o'qib olamiz."""
    if not is_allowed(update):
        await deny(update)
        return

    parsed = parse_cost_report(update.message.text)
    if not parsed:
        await update.message.reply_text(
            "Bu xabardan tannarxni ajrata olmadim. «➕ Ustama: ...» bilan "
            "boshlanadigan hisobotni yuboring."
        )
        return

    bases, finals = parsed
    summary = "\n".join(
        f"🧴 <b>{html.escape(k)}</b> — {html.escape(v)}" for k, v in bases.items()
    )

    product = find_product_by_prices(finals)
    if not product:
        await update.message.reply_text(
            "Tannarxni o'qidim, lekin qaysi tovarga tegishli ekanini topa olmadim "
            "— yakuniy narxlar bazadagi hech bir tovarga mos kelmadi "
            "(post keyin tahrirlangan bo'lishi mumkin).\n\n"
            f"{summary}\n\n"
            "Tovar raqamini o'zingiz ko'rsating: /tannarx 101",
            parse_mode="HTML",
        )
        return

    store.update_product(product["id"], base_prices=bases)
    await update.message.reply_text(
        f"✅ 🆔 <b>{product['id']}</b> — {html.escape(product.get('title', '')[:50])}\n"
        "Tannarx saqlandi:\n\n"
        f"{summary}\n\n"
        "Endi bu tovarga oldindan to'lov shu summada so'raladi.",
        parse_mode="HTML",
    )


def parse_cost_text(text: str, labels: list[str]) -> dict[str, float] | None:
    """"570 770 970" → {"50 ml": 570.0, ...}. Soni mos kelmasa None."""
    numbers = [float(n.replace(",", ".")) for n in re.findall(r"\d+(?:[.,]\d+)?", text)]
    if len(numbers) != len(labels):
        return None
    return dict(zip(labels, numbers))


async def cost_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """/tannarx 101 — eski tovarga tannarxni kiritish.

    Tannarx saqlanmagan tovarlarda oldindan to'lov eski usulda (ulush bilan)
    olinadi va u Poizon'ga to'lanadigan pulni qoplamaydi. Shu komanda orqali
    tovarni qayta joylamasdan tuzatish mumkin.
    """
    if not is_allowed(update):
        await deny(update)
        return ConversationHandler.END
    if not context.args:
        await update.message.reply_text(
            "<b>Eski tovarlarga tannarx kiritishning uch yo'li:</b>\n\n"
            "1️⃣ <b>Hammasini birdan</b> — chat eksportini yuboring.\n"
            f"{EXPORT_HELP}\n\n"
            "2️⃣ <b>Bittalab</b> — eski «➕ Ustama: ...» xabarini shu yerga "
            "qayta yuboring, bot tovarni o'zi topadi.\n\n"
            "3️⃣ <b>Qo'lda</b> — <code>/tannarx 101</code> deb yozing, "
            "Poizon ¥ narxini so'rayman.\n\n"
            "Qaysi tovarlarda tannarx yo'qligi: /tovarlar",
            parse_mode="HTML",
        )
        return ConversationHandler.END

    product_id = context.args[0].lstrip("#")
    product = store.get_product(product_id)
    if not product:
        await update.message.reply_text(f"🆔 {product_id} topilmadi.")
        return ConversationHandler.END

    labels = list(product.get("prices", {}).keys())
    if not labels:
        await update.message.reply_text(
            f"🆔 {product_id} da narx variantlari yo'q — tannarx yozib bo'lmaydi."
        )
        return ConversationHandler.END

    context.user_data["cost_product_id"] = product_id
    context.user_data["cost_labels"] = labels

    lines = [
        f"🆔 <b>{product_id}</b> — {html.escape(product.get('title', '')[:60])}",
    ]
    if product.get("url"):
        lines.append(f"🔗 {html.escape(product['url'])}")
    if product.get("base_prices"):
        lines.append("")
        lines.append("ℹ️ Bu tovarda tannarx bor, qayta yozasiz.")
    lines.append("")
    lines.append("Har bir variant uchun Poizon <b>¥</b> narxini tartib bilan yozing:")
    lines.append(html.escape(", ".join(labels)))
    lines.append("")
    lines.append(f"Masalan: {' '.join(['770'] * len(labels))}")
    lines.append("Bekor qilish: /cancel")

    await update.message.reply_text("\n".join(lines), parse_mode="HTML")
    return PRODUCT_COST


async def handle_product_cost(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    product_id = context.user_data.get("cost_product_id")
    labels = context.user_data.get("cost_labels", [])
    if not product_id or not labels:
        await update.message.reply_text("Tovar ma'lumoti yo'qoldi. /tannarx dan boshlang.")
        return ConversationHandler.END

    parsed = parse_cost_text(update.message.text, labels)
    if parsed is None:
        await update.message.reply_text(
            f"{len(labels)} ta son kerak edi ({', '.join(labels)}).\n"
            f"Masalan: {' '.join(['770'] * len(labels))}"
        )
        return PRODUCT_COST

    rate, rate_date = await asyncio.to_thread(fetch_cny_rate)
    base_prices = {label: format_uzs(cny * rate) for label, cny in parsed.items()}
    store.update_product(product_id, base_prices=base_prices)

    lines = [f"✅ Tannarx saqlandi (kurs {rate_date}: 1 ¥ = {rate:,.2f} so'm)".replace(",", " ")]
    lines.append("")
    for label, value in base_prices.items():
        lines.append(f"🧴 <b>{html.escape(label)}</b> — {html.escape(value)}")
    lines.append("")
    lines.append("Endi bu tovarga oldindan to'lov shu summada so'raladi.")

    await update.message.reply_text("\n".join(lines), parse_mode="HTML")
    context.user_data.clear()
    return ConversationHandler.END


async def order_timeout(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Buyurtma yarim yo'lda qolib ketgan — adminni ogohlantirib, tozalaymiz."""
    try:
        await notify_abandoned(update, context)
    except Exception:
        # Xabar ketmasa ham mijozning holati baribir tozalanishi kerak
        log.exception("tugallanmagan buyurtma haqida xabar yuborilmadi")
    context.user_data.clear()
    if update.effective_message:
        await update.effective_message.reply_text(
            "⏳ Buyurtma vaqti tugadi.\n\n"
            f"Qaytadan boshlash uchun {CHANNEL} kanalidagi «🛒 Buyurtma berish» "
            "havolasini bosing yoki tovar raqamini yozing.",
            reply_markup=ReplyKeyboardRemove(),
        )
    return ConversationHandler.END


async def unknown_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Hech bir oqimga tushmagan xabar — mijozniki bo'lsa operatorga uzatamiz."""
    if is_allowed(update):
        await update.message.reply_text(
            "Tovar joylash uchun Poizon (Dewu) linkini yuboring.\n"
            "Buyurtmalarni ko'rish: /buyurtmalar"
        )
        return

    # Mijoz shunchaki yozgan — bu savol yoki izoh. Operator bot ichida
    # o'qib, shu yerning o'zidan javob bera oladi.
    await relay_to_admins(update, context)
    await update.message.reply_text(
        "✅ Xabaringiz operatorga yuborildi — tez orada javob beradi.\n\n"
        f"Buyurtma berish uchun {CHANNEL} kanalimizdan tovarni tanlang yoki "
        "tovar raqamini yozing (masalan: 101)"
    )


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Kutilmagan xato botni to'xtatib qo'ymasin — yozib qo'yamiz va davom etamiz."""
    log.exception("Ishlov berishda xato", exc_info=context.error)
    try:
        if isinstance(update, Update) and update.effective_message:
            await update.effective_message.reply_text(
                "❌ Kutilmagan xato yuz berdi. Qaytadan urinib ko'ring yoki /start bosing."
            )
    except Exception:
        pass


def main() -> None:
    missing = settings.missing_required()
    if missing:
        raise SystemExit(
            "Sozlamalar yetishmayapti: " + ", ".join(missing) + "\n"
            "Ularni environment variable sifatida bering yoki config.json ga yozing "
            "(namuna: .env.example)."
        )

    # Bitta nusxa: ikkinchisi (masalan, Windows vazifasi + qo'lda start_bot.bat) birinchisi to'xtashini kutadi.
    # Aks holda ikkalasi Telegram'dan bir vaqtda xabar so'rab (Conflict), bir-biriga xalaqit beradi.
    hidewin.hide_console()   # qora oynasiz: xodimlar botni tasodifan yopib qo'ymaydi
    instance.acquire(selfupdate.BASE / "bot.lock")
    threading.Thread(target=hidewin.fix_startup_shortcut, daemon=True, name="lnk").start()

    app = Application.builder().token(settings.BOT_TOKEN).build()
    app.add_error_handler(on_error)
    # Admin yuborgan ZIP — kod yangilanishi. Alohida guruhda, hamma suhbatlardan oldin tekshiriladi;
    # admin bo'lmasa, fayl odatdagi handlerlarga (to'lov cheki va h.k.) o'tadi.
    app.add_handler(MessageHandler(filters.Document.FileExtension("zip"), update_zip), group=-1)

    # Mini App tugmasi klaviaturada turgani uchun undan kelgan ma'lumot
    # suhbatning istalgan bosqichida qabul qilinishi kerak
    webapp_handler = MessageHandler(filters.StatusUpdate.WEB_APP_DATA, handle_webapp_data)

    conv = ConversationHandler(
        # Faqat havola bor xabar suhbatni boshlaydi — shunda xaridorning
        # oddiy "101" raqami bu yerga tushib qolmaydi
        entry_points=[
            MessageHandler(
                filters.TEXT & ~filters.COMMAND & filters.Regex(r"https?://"),
                handle_link,
            )
        ],
        states={
            WAITING_CNY_PRICES: [
                webapp_handler,
                MessageHandler(filters.TEXT & ~filters.COMMAND, handle_cny_prices),
            ],
            WAITING_DELIVERY: [
                webapp_handler,
                MessageHandler(filters.TEXT & ~filters.COMMAND, handle_delivery),
            ],
            WAITING_MARKUP: [
                webapp_handler,
                MessageHandler(filters.TEXT & ~filters.COMMAND, handle_markup),
            ],
            WAITING_CONFIRM: [
                webapp_handler,
                # buy:/ask:/size: xaridor oqimiga, rep: esa javob berishga
                # tegishli — adminning tasdiq tugmalari bilan aralashmasin
                CallbackQueryHandler(
                    handle_confirm, pattern=r"^(?!buy:|ask:|size:|rep:)"
                ),
            ],
            WAITING_EDIT: [
                webapp_handler,
                MessageHandler(filters.TEXT & ~filters.COMMAND, handle_edit_text),
            ],
        },
        fallbacks=[CommandHandler("cancel", cancel)],
    )

    # Xaridor oqimi: kanaldagi havola (/start 101) yoki shunchaki raqam
    order_conv = ConversationHandler(
        entry_points=[
            CommandHandler("start", start),
            MessageHandler(filters.Regex(r"^#?\d{1,6}$"), start_order_by_id),
            # «Savol berish» eski xabardan ham ishlasin
            CallbackQueryHandler(ask_question_start, pattern=r"^ask:"),
        ],
        states={
            ORDER_CONTACT: [
                CallbackQueryHandler(handle_order_variant, pattern=r"^buy:"),
                CallbackQueryHandler(ask_question_start, pattern=r"^ask:"),
                MessageHandler(
                    filters.CONTACT | (filters.TEXT & ~filters.COMMAND),
                    handle_order_contact,
                ),
            ],
            ORDER_SIZE: [
                CallbackQueryHandler(send_size_guide, pattern=r"^size:guide$"),
                CallbackQueryHandler(ask_question_start, pattern=r"^ask:"),
                MessageHandler(filters.TEXT & ~filters.COMMAND, handle_order_size),
            ],
            ORDER_QUESTION: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, handle_question),
            ],
            ORDER_RECEIPT: [
                CallbackQueryHandler(ask_question_start, pattern=r"^ask:"),
                MessageHandler(
                    filters.PHOTO | filters.Document.ALL | (filters.TEXT & ~filters.COMMAND),
                    handle_order_receipt,
                ),
            ],
            # TypeHandler — chunki oxirgi yangilanish tugma bosilishi ham
            # bo'lishi mumkin, u holda MessageHandler ishlamay qoladi
            ConversationHandler.TIMEOUT: [
                TypeHandler(Update, order_timeout),
            ],
        },
        fallbacks=[CommandHandler("cancel", cancel)],
        # Xaridor yarim yo'lda tashlab ketsa, holat osilib qolmasin —
        # aks holda keyingi xabari telefon raqami deb qabul qilinadi
        conversation_timeout=ORDER_TIMEOUT_MINUTES * 60,
    )

    # Tovarni tahrirlash — /tahrirlash 101 dan keyin yangi matn kutiladi
    edit_conv = ConversationHandler(
        entry_points=[CommandHandler("tahrirlash", edit_product_command)],
        states={
            PRODUCT_EDIT: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, handle_product_edit)
            ],
        },
        fallbacks=[CommandHandler("cancel", cancel)],
        conversation_timeout=ORDER_TIMEOUT_MINUTES * 60,
    )

    # Eski tovarga tannarx kiritish — /tannarx 101 dan keyin ¥ narxlar kutiladi
    cost_conv = ConversationHandler(
        entry_points=[CommandHandler("tannarx", cost_command)],
        states={
            PRODUCT_COST: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, handle_product_cost)
            ],
        },
        fallbacks=[CommandHandler("cancel", cancel)],
        conversation_timeout=ORDER_TIMEOUT_MINUTES * 60,
    )

    # Admin mijozga bot nomidan javob yozadi — xabarlar bot ichida qoladi
    reply_conv = ConversationHandler(
        entry_points=[CallbackQueryHandler(admin_reply_start, pattern=r"^rep:\d+$")],
        states={
            ADMIN_REPLY: [
                MessageHandler(
                    (filters.TEXT | filters.PHOTO) & ~filters.COMMAND,
                    handle_admin_reply,
                ),
            ],
        },
        fallbacks=[CommandHandler("cancel", cancel)],
        conversation_timeout=ORDER_TIMEOUT_MINUTES * 60,
    )

    app.add_handler(CommandHandler("buyurtmalar", orders_command))
    app.add_handler(CommandHandler("xarajat", xarajat_command))
    app.add_handler(CommandHandler("tovarlar", products_command))
    app.add_handler(CommandHandler("rasmlar", backfill_images_command))
    app.add_handler(CommandHandler("ochirish", delete_product_command))
    app.add_handler(CallbackQueryHandler(handle_status_change, pattern=r"^st:"))
    app.add_handler(CallbackQueryHandler(handle_delete_confirm, pattern=r"^del:"))
    app.add_handler(edit_conv)
    app.add_handler(cost_conv)
    # Eski «➕ Ustama» hisoboti qayta yuborilsa — tannarxni o'zi o'qib oladi.
    # Suhbatlardan oldin turadi, aks holda narx kutilayotgan bosqichga tushadi.
    app.add_handler(MessageHandler(
        filters.TEXT & ~filters.COMMAND & filters.Regex(r"🧴[^\n]*→\s*💰"),
        handle_cost_report,
    ))
    # Telegram chat eksporti (result.json) — hammasiga birdan tannarx
    app.add_handler(MessageHandler(
        filters.Document.FileExtension("json"), handle_chat_export
    ))
    # reply_conv birinchi: admin javob yozayotganda uning matni tovar
    # narxi yoki raqami deb qabul qilinib ketmasin
    app.add_handler(reply_conv)
    # Tartib muhim: admin suhbati birinchi tekshirilsin, aks holda u narx
    # kiritayotganda yozgan "770" tovar raqami deb qabul qilinadi
    app.add_handler(conv)
    app.add_handler(order_conv)
    # Eng oxirida: yuqoridagilarga tushmagan xabarlarga javob beramiz
    app.add_handler(
        MessageHandler((filters.TEXT | filters.PHOTO) & ~filters.COMMAND, unknown_message)
    )

    app.post_init = remember_bot_username
    if app.job_queue:
        app.job_queue.run_repeating(flush_expenses, interval=300, first=30, name="expenses_outbox")
    api.start(settings.API_PORT, site_hooks())
    log.info("Bot ishga tushmoqda...")
    app.run_polling()


async def remember_bot_username(app: Application) -> None:
    """Deep link uchun bot username'ini aniqlab olamiz."""
    global BOT_USERNAME, APP, MAIN_LOOP
    # Sayt API'si (boshqa oqim) xabar yuborishi uchun
    APP, MAIN_LOOP = app, asyncio.get_running_loop()
    me = await app.bot.get_me()
    BOT_USERNAME = me.username
    log.info("Bot: @%s | tovarlar: %s", BOT_USERNAME, store.product_count())
    await announce_update(app)


# ---------- Telegram orqali yangilash (admin ZIP yuboradi) ----------

UPDATE_MARK = selfupdate.BASE / "backups" / "update_pending.txt"


def can_update(update: Update) -> bool:
    """Kodni faqat admin yangilaydi: sozlamadagi ADMIN_ID'lar, ular berilmagan bo'lsa — ruxsat etilgan username."""
    user = update.effective_user
    if not user:
        return False
    if settings.ADMIN_IDS:
        return user.id in settings.ADMIN_IDS
    return is_allowed(update)


async def update_zip(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin yuborgan ZIP: tekshirish -> fayllarni almashtirish -> qayta ishga tushish.
    Admin bo'lmaganlarning fayli odatdagidek (masalan, to'lov cheki) keyingi handlerlarga o'tadi."""
    if not can_update(update):
        return
    msg = update.effective_message
    if selfupdate.on_railway():
        await msg.reply_text("Bot Railway'da ishlayapti: u yerda yangilash GitHub'ga push orqali bo'ladi.")
        raise ApplicationHandlerStop
    wait = await msg.reply_text("📦 Arxivni oldim. Tekshiryapman — bir-ikki daqiqa…")
    try:
        f = await msg.document.get_file(read_timeout=120)
        data = bytes(await f.download_as_bytearray(read_timeout=120))
        res = await asyncio.to_thread(selfupdate.apply, data)
    except selfupdate.UpdateError as e:
        await wait.edit_text(f"❌ Yangilanmadi: {e}")
        raise ApplicationHandlerStop
    except Exception as e:  # noqa: BLE001
        log.exception("yangilash")
        await wait.edit_text(f"❌ Yangilanmadi: {e}")
        raise ApplicationHandlerStop
    if not res["changed"]:
        await wait.edit_text("👌 Kod allaqachon shunday — yangilanadigan narsa yo'q.")
        raise ApplicationHandlerStop
    changed = res["changed"]
    names = ", ".join(changed[:8]) + (f" va yana {len(changed) - 8} ta" if len(changed) > 8 else "")
    lines = [f"✅ Yangilandi: {len(changed)} ta fayl ({names})", f"🧪 {res['check']}"]
    if res["deps"]:
        lines.append("📚 Kutubxonalar yangilandi")
    elif res.get("deps_pending"):
        lines.append("📚 Kutubxonalarni qayta yonishda o'rnataman (hozir fayllari bot band qilgan)"
                     if os.getenv("MALSTORE_LOOP") == "task" else
                     "⚠️ Kutubxonalar yangilanmadi (fayllari band) — serverda update.bat ni ishga tushiring")
    if res["kept"]:
        lines.append(f"⚠️ Almashtirilmadi (hozir ishlayapti): {', '.join(res['kept'])} — buni update.bat qiladi")
    lines.append(f"💾 Eski fayllar: backups/{res['backup'].name}")
    lines.append("🔄 Qayta ishga tushyapman, ~15 soniyada qaytaman…")
    await wait.edit_text("\n".join(lines))
    try:
        UPDATE_MARK.parent.mkdir(exist_ok=True)
        UPDATE_MARK.write_text(str(msg.chat_id), encoding="utf-8")
    except OSError as e:
        log.warning("yangilash belgisi yozilmadi: %s", e)
    plan = await asyncio.to_thread(selfupdate.restart_plan)
    if plan == "spawn":
        await asyncio.to_thread(selfupdate.spawn_new)
    log.info("yangilash qo'llandi, qayta ishga tushish (%s)", plan)
    context.application.stop_running()
    raise ApplicationHandlerStop


async def xarajat_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/xarajat <kalit> [url] — xarajatlar boti bilan ulash; /xarajat off — uzish; /xarajat — holati."""
    if not can_update(update):
        await deny(update)
        return
    msg = update.effective_message
    args = context.args or []
    if args and args[0].lower() == "off":
        expenses_link.clear_link()
        await msg.reply_text("🔌 Xarajatlar boti bilan aloqa uzildi.")
        return
    if args:
        try:
            await msg.delete()   # kalit chatda qolmasin
        except Exception:  # noqa: BLE001
            pass
        url = args[1] if len(args) > 1 else expenses_link.DEFAULT_URL
        if not url.startswith(("http://127.0.0.1", "http://localhost")):
            await msg.chat.send_message("Faqat shu kompyuterdagi xarajatlar boti: http://127.0.0.1:<port>")
            return
        expenses_link.set_link(args[0], url)
        ok = await asyncio.to_thread(expenses_link.ping)
        left = await asyncio.to_thread(expenses_link.flush) if ok else len(expenses_link.outbox())
        await msg.chat.send_message(
            ("💼 Ulandi: endi buyurtma holati o'zgarsa (✅ tasdiq, 🎉 topshirildi, ❌ bekor), daromad, tannarx va "
             "kargo xarajatlar botining 💼 hamyoniga o'zi yoziladi." if ok else
             "⚠️ Kalit saqlandi, lekin xarajatlar boti javob bermadi — u shu kompyuterda ishlayaptimi?")
            + (f"\n📮 Navbatda yetkazilmagan: {left}" if left else ""))
        return
    link = expenses_link.get_link()
    if not link:
        await msg.reply_text("Ulanmagan. Xarajatlar botida /malstore — u bergan /xarajat … buyrug'ini shu yerga yuboring.")
        return
    ok = await asyncio.to_thread(expenses_link.ping, link)
    left = await asyncio.to_thread(expenses_link.flush) if ok else len(expenses_link.outbox())
    await msg.reply_text(f"💼 Ulangan: {link['url']} · " + ("javob beryapti ✅" if ok else "javob bermayapti ⚠️")
                         + (f"\n📮 Navbatda: {left} — bot javob bersa, o'zi yetkaziladi" if left else ""))


async def announce_update(app: Application) -> None:
    """Yangilashdan keyin qayta yoqilganda — yuborgan adminga xabar."""
    try:
        chat = UPDATE_MARK.read_text(encoding="utf-8").strip()
    except OSError:
        return
    try:
        UPDATE_MARK.unlink()
        await app.bot.send_message(int(chat), "🔄 Bot qayta ishga tushdi — yangi versiya ishlayapti.")
    except Exception as e:  # noqa: BLE001
        log.warning("yangilash haqida xabar yuborilmadi: %s", e)


async def start_order_by_id(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Xaridor shunchaki tovar raqamini yozsa."""
    return await show_product_for_order(update, context, update.message.text)


if __name__ == "__main__":
    main()
