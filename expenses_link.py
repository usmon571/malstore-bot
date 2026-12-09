"""Xarajatlar boti bilan bog'lanish (o'sha kompyuterda): buyurtma holati o'zgarsa, biznes daromadi va tannarxi
xarajatlar botining 💼 hamyoniga o'zi yoziladi.

  ✅ tasdiq (to'lov tasdiqlandi), 🚚 yo'lda, 📦 keldi → daromad: oldindan to'lov; xarajat: tovar tannarxi (base_prices)
                                                    va kargo (cargo_prices — e'lon qilishda kiritilgan yetkazib berish)
  🎉 topshirildi                                    → yana: qolgan to'lov (narx − oldindan to'lov)
  ❌ bekor                                           → shu buyurtma bo'yicha yozilganlarning hammasi olib tashlanadi
Har bir yozuvning o'z id'si bor (malstore:12:prepay) — tugma ikki marta bosilsa ham ikki marta yozilmaydi.
Xarajatlar boti o'chiq bo'lsa, yozuvlar navbatga (expenses_outbox.json) tushadi va keyin o'sha tartibda yetkaziladi —
hech narsa yo'qolmaydi (id'lar tufayli qayta yuborish ikki marta yozmaydi).
Ulash: xarajatlar botida /malstore → u bergan "/xarajat <kalit>" buyrug'ini shu botga yuboring.
"""
from __future__ import annotations

import json
import logging
import re

import requests

import settings

log = logging.getLogger("malstore-bot.expenses")
LINK_FILE = settings.DATA_DIR / "expenses_link.json"
OUTBOX_FILE = settings.DATA_DIR / "expenses_outbox.json"
OUTBOX_MAX = 500          # juda uzoq o'chiq qolsa ham fayl cheksiz o'smasin
DEFAULT_URL = "http://127.0.0.1:8090"
PAID = ("tasdiq", "yolda", "keldi", "topshirildi")   # shu holatlarda to'lov olingan


def get_link() -> dict | None:
    try:
        d = json.loads(LINK_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return d if d.get("key") else None


def set_link(key: str, url: str = DEFAULT_URL) -> None:
    LINK_FILE.write_text(json.dumps({"key": key, "url": url.rstrip("/")}), encoding="utf-8")


def clear_link() -> None:
    try:
        LINK_FILE.unlink()
    except OSError:
        pass


def uzs(text) -> int:
    """"1 250 000 so'm" → 1250000; bo'sh yoki "—" → 0."""
    digits = re.sub(r"\D", "", str(text or ""))
    return int(digits) if digits else 0


def events(order: dict, product: dict | None, status_key: str) -> dict:
    """Buyurtma holati uchun xarajatlar botiga yuboriladigan ma'lumot."""
    no = order["no"]
    if status_key == "bekor":
        return {"cancel": f"malstore:{no}:"}
    if status_key not in PAID:
        return {}
    product = product or {}
    what = " ".join(x for x in (product.get("title") or "", order.get("variant") or "",
                                order.get("size") or "") if x).strip()[:80]
    merchant = f"MalStore #{no}"
    prepay = uzs(order.get("prepay"))
    price = uzs(order.get("price"))
    base = uzs((product.get("base_prices") or {}).get(order.get("variant") or "", ""))
    cargo = uzs((product.get("cargo_prices") or {}).get(order.get("variant") or "", ""))
    out = []
    if prepay:
        out.append({"id": f"malstore:{no}:prepay", "kind": "inc", "amount": prepay, "category": "Доход",
                    "merchant": merchant, "note": f"oldindan to'lov · {what}"[:100]})
    if base:
        out.append({"id": f"malstore:{no}:goods", "kind": "exp", "amount": base, "category": "Товары (бизнес)",
                    "merchant": merchant, "note": f"tannarx (Poizon) · {what}"[:100]})
    if cargo:
        out.append({"id": f"malstore:{no}:cargo", "kind": "exp", "amount": cargo, "category": "Доставка и карго",
                    "merchant": merchant, "note": f"kargo · {what}"[:100]})
    if status_key == "topshirildi" and price > prepay:
        out.append({"id": f"malstore:{no}:rest", "kind": "inc", "amount": price - prepay, "category": "Доход",
                    "merchant": merchant, "note": f"qolgan to'lov · {what}"[:100]})
    return {"events": out} if out else {}


def outbox() -> list[dict]:
    try:
        d = json.loads(OUTBOX_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return d if isinstance(d, list) else []


def _save_outbox(items: list[dict]) -> None:
    if not items:
        try:
            OUTBOX_FILE.unlink()
        except OSError:
            pass
        return
    tmp = OUTBOX_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(items[-OUTBOX_MAX:], ensure_ascii=False), encoding="utf-8")
    tmp.replace(OUTBOX_FILE)


def _post(link: dict, payload: dict) -> str:
    """"ok" | "retry" (bot o'chiq yoki vaqtincha xato — keyin yana) | "key" (kalit eskirgan) | "bad" (rad etildi)."""
    try:
        r = requests.post(f"{link['url']}/api/business", json=payload, headers={"X-Key": link["key"]}, timeout=10)
    except requests.RequestException as e:
        log.warning("xarajatlar botiga yetmadi: %s", e)
        return "retry"
    if r.status_code == 200:
        return "ok"
    if r.status_code == 401:
        return "key"
    if r.status_code >= 500 or r.status_code == 429:
        return "retry"
    log.warning("xarajatlar boti rad etdi (%s): %s", r.status_code, r.text[:200])
    return "bad"


def flush() -> int:
    """Navbatdagilarni tartib bilan yuborish (birinchisi yetmasa — to'xtaymiz, tartib buzilmasin).
    Qaytaradi: navbatda qolganlar soni."""
    items = outbox()
    link = get_link()
    if not items or not link:
        return len(items)
    while items:
        res = _post(link, items[0])
        if res in ("retry", "key"):     # kalit yangilansa (/xarajat) — o'sha yozuvlar yetkaziladi
            break
        items.pop(0)                    # "ok" yoki "bad" (qayta yuborish foyda bermaydi)
    _save_outbox(items)
    return len(items)


def send(payload: dict) -> str:
    """"" — ulanmagan yoki yuboradigan narsa yo'q; "ok"; "queued" — navbatda, keyin yetkaziladi; aks holda xato matni."""
    link = get_link()
    if not link or not payload:
        return ""
    if flush():                         # oldingilari hali yetmagan — tartib uchun bu ham navbatga
        _save_outbox(outbox() + [payload])
        return "queued"
    res = _post(link, payload)
    if res == "ok":
        return "ok"
    if res == "bad":
        return "xarajatlar boti rad etdi"
    _save_outbox(outbox() + [payload])
    if res == "key":
        return "kalit eskirgan — xarajatlar botida /malstore, keyin yangi /xarajat (yozuvlar navbatda turibdi)"
    return "queued"


def ping(link: dict | None = None) -> bool:
    link = link or get_link()
    if not link:
        return False
    try:
        return requests.get(f"{link['url']}/health", timeout=5).status_code == 200
    except requests.RequestException:
        return False
