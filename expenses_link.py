"""Xarajatlar boti bilan bog'lanish (o'sha kompyuterda): buyurtma holati o'zgarsa, biznes daromadi va tannarxi
xarajatlar botining 💼 hamyoniga o'zi yoziladi.

  ✅ tasdiq (to'lov tasdiqlandi), 🚚 yo'lda, 📦 keldi → daromad: oldindan to'lov; xarajat: tovar tannarxi (base_prices)
  🎉 topshirildi                                    → yana: qolgan to'lov (narx − oldindan to'lov)
  ❌ bekor                                           → shu buyurtma bo'yicha yozilganlarning hammasi olib tashlanadi
Har bir yozuvning o'z id'si bor (malstore:12:prepay) — tugma ikki marta bosilsa ham ikki marta yozilmaydi.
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
    out = []
    if prepay:
        out.append({"id": f"malstore:{no}:prepay", "kind": "inc", "amount": prepay, "category": "Доход",
                    "merchant": merchant, "note": f"oldindan to'lov · {what}"[:100]})
    if base:
        out.append({"id": f"malstore:{no}:goods", "kind": "exp", "amount": base, "category": "Товары (бизнес)",
                    "merchant": merchant, "note": f"tannarx (Poizon) · {what}"[:100]})
    if status_key == "topshirildi" and price > prepay:
        out.append({"id": f"malstore:{no}:rest", "kind": "inc", "amount": price - prepay, "category": "Доход",
                    "merchant": merchant, "note": f"qolgan to'lov · {what}"[:100]})
    return {"events": out} if out else {}


def send(payload: dict) -> str:
    """"" — ulanmagan yoki yuboradigan narsa yo'q; "ok"; aks holda xato matni."""
    link = get_link()
    if not link or not payload:
        return ""
    try:
        r = requests.post(f"{link['url']}/api/business", json=payload, headers={"X-Key": link["key"]}, timeout=10)
    except requests.RequestException as e:
        log.warning("xarajatlar botiga yetmadi: %s", e)
        return "xarajatlar boti javob bermadi"
    if r.status_code == 401:
        return "kalit eskirgan — xarajatlar botida /malstore, keyin yangi /xarajat"
    if r.status_code != 200:
        return f"xato {r.status_code}"
    return "ok"


def ping(link: dict | None = None) -> bool:
    link = link or get_link()
    if not link:
        return False
    try:
        return requests.get(f"{link['url']}/health", timeout=5).status_code == 200
    except requests.RequestException:
        return False
