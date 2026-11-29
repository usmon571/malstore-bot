"""
Pinduoduo (拼多多) mahsulot ma'lumotini Duoduo Jinbao (多多进宝) rasmiy API'si
orqali oladi.

Nega API: Pinduoduo'ning mobil sahifasi (mobile.yangkeduo.com/goods.html)
loginsiz ochilmaydi — darhol telefon+SMS login sahifasiga o'tkazadi va
sahifadagi ma'lumotda faqat {"needLogin": true} bo'ladi. Shuning uchun
Dewu'dagi kabi brauzer bilan o'qib bo'lmaydi.

Kerakli sozlamalar (config.json yoki environment):
    pdd_client_id      / PDD_CLIENT_ID      — open.pinduoduo.com ilova ID'si
    pdd_client_secret  / PDD_CLIENT_SECRET  — ilova siri
    pdd_pid            / PDD_PID            — Jinbao promo-joy ID'si (masalan 12345_67890)

Ish tartibi:
    1. Linkdan goods_id (yoki Jinbao linkida goods_sign) ajratiladi; qisqa
       ulashish linklari avval redirect orqali ochiladi.
    2. pdd.ddk.goods.detail — goods_sign bilan, bo'lmasa goods_id_list bilan.
    3. Agar detail goods_id bilan ishlamasa — pdd.ddk.goods.search
       (keyword = link / goods_id) orqali goods_sign topiladi va detail qayta so'raladi.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import time
from urllib.parse import parse_qs, unquote, urlparse

import requests

import settings
from scraper import ProductData, translate_product

log = logging.getLogger("malstore-pdd")

GATEWAY = "https://gw-api.pinduoduo.com/api/router"

PDD_CLIENT_ID = str(settings.get("pdd_client_id", "PDD_CLIENT_ID", "") or "").strip()
PDD_CLIENT_SECRET = str(settings.get("pdd_client_secret", "PDD_CLIENT_SECRET", "") or "").strip()
PDD_PID = str(settings.get("pdd_pid", "PDD_PID", "") or "").strip()

PDD_HOSTS = ("yangkeduo.com", "pinduoduo.com", "pdd.cn", "pddpic.com")

MOBILE_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1"
)

# PDD linklari faqat ASCII — xitoycha matn/tinish belgisi kelganda URL tugaydi
# (ulashish xabarida link ortidan darhol "，快来…" yozilgan bo'ladi).
URL_RE = re.compile(r"https?://[!-~]+")

GOODS_ID_RE = re.compile(r"goods_id(?:=|%3D|%253D)(\d{6,})", re.I)
GOODS_SIGN_RE = re.compile(r"goods_sign(?:=|%3D|%253D)([A-Za-z0-9_\-]{10,})", re.I)


class PddApiError(Exception):
    pass


def is_configured() -> bool:
    return bool(PDD_CLIENT_ID and PDD_CLIENT_SECRET)


def is_pdd_link(url: str) -> bool:
    try:
        host = urlparse(url).netloc.lower()
    except Exception:
        return False
    return any(host == h or host.endswith("." + h) for h in PDD_HOSTS)


def extract_pdd_url(text: str) -> str | None:
    """Matndan Pinduoduo linkini topadi (ulashish xabari ichida bo'lsa ham)."""
    for match in URL_RE.finditer(text):
        candidate = match.group(0).rstrip("，,。.!！?？、）)】\"'")
        if is_pdd_link(candidate):
            return candidate
    return None


def parse_ids(text: str) -> tuple[str, str]:
    """URL (yoki istalgan matn) ichidan (goods_id, goods_sign) ni topadi.
    Login sahifasiga yo'naltirilgan URL'da goods_id "from=" ichida kodlangan
    bo'ladi — shuning uchun bir necha marta decode qilib qidiramiz."""
    variants = [text]
    for _ in range(2):
        variants.append(unquote(variants[-1]))
    goods_id = goods_sign = ""
    for v in variants:
        try:
            qs = parse_qs(urlparse(v).query)
        except Exception:
            qs = {}
        if not goods_id:
            if qs.get("goods_id", [""])[0].isdigit():
                goods_id = qs["goods_id"][0]
            elif m := GOODS_ID_RE.search(v):
                goods_id = m.group(1)
        if not goods_sign:
            if qs.get("goods_sign"):
                goods_sign = qs["goods_sign"][0]
            elif m := GOODS_SIGN_RE.search(v):
                goods_sign = m.group(1)
    return goods_id, goods_sign


def resolve_ids(url: str, session: requests.Session | None = None) -> tuple[str, str]:
    """Avval linkning o'zidan, topilmasa redirect zanjiri va sahifa matnidan qidiradi
    (qisqa ulashish linklari uchun)."""
    goods_id, goods_sign = parse_ids(url)
    if goods_id or goods_sign:
        return goods_id, goods_sign
    s = session or requests.Session()
    try:
        resp = s.get(url, headers={"User-Agent": MOBILE_UA}, timeout=20, allow_redirects=True)
    except requests.RequestException as e:
        log.warning("PDD linkini ochib bo'lmadi: %s", e)
        return "", ""
    chain = [r.headers.get("Location", "") for r in resp.history] + [resp.url, resp.text[:200_000]]
    for part in chain:
        gid, gsign = parse_ids(part)
        goods_id = goods_id or gid
        goods_sign = goods_sign or gsign
    return goods_id, goods_sign


def sign_params(params: dict[str, str], secret: str, upper: bool = True) -> str:
    """PDD imzosi: kalitlar ASCII tartibida, key+value ketma-ket ulanadi,
    ikki chetiga client_secret qo'yiladi, MD5."""
    base = "".join(f"{k}{params[k]}" for k in sorted(params) if k != "sign")
    digest = hashlib.md5(f"{secret}{base}{secret}".encode("utf-8")).hexdigest()
    return digest.upper() if upper else digest


def _custom_parameters() -> str:
    return json.dumps({"uid": "malstore"}, separators=(",", ":"))


def call(api_type: str, business: dict, session: requests.Session | None = None) -> dict:
    """Jinbao API'ni chaqiradi va javobning ichki qismini qaytaradi."""
    if not is_configured():
        raise PddApiError("Pinduoduo API sozlanmagan (pdd_client_id / pdd_client_secret)")
    s = session or requests.Session()

    params: dict[str, str] = {
        "type": api_type,
        "client_id": PDD_CLIENT_ID,
        "timestamp": str(int(time.time())),
        "data_type": "JSON",
        "version": "V1",
    }
    for k, v in business.items():
        if v is None or v == "":
            continue
        params[k] = v if isinstance(v, str) else json.dumps(v, separators=(",", ":"), ensure_ascii=False)

    data: dict = {}
    # Hujjatlarda imzo katta harf bilan; ba'zi manbalar kichik harf deydi —
    # imzo xatosi bo'lsa ikkinchi variant bilan bir marta qayta urinamiz.
    for upper in (True, False):
        params["sign"] = sign_params(params, PDD_CLIENT_SECRET, upper=upper)
        try:
            resp = s.post(GATEWAY, data=params, timeout=20)
            data = resp.json()
        except (requests.RequestException, ValueError) as e:
            raise PddApiError(f"Pinduoduo API'ga ulanib bo'lmadi: {e}") from e
        err = data.get("error_response")
        if not err:
            break
        msg = f"{err.get('error_msg', '')} {err.get('sub_msg', '')}".strip()
        if upper and "sign" in msg.lower():
            continue
        raise PddApiError(f"{err.get('error_code', '')} {msg}".strip())

    key = api_type.replace("pdd.", "", 1).replace(".", "_") + "_response"
    # masalan pdd.ddk.goods.detail → goods_detail_response
    for candidate in (key, key.replace("ddk_", "", 1)):
        if candidate in data:
            return data[candidate]
    # nomi kutilmagan bo'lsa ham bitta *_response kalitini qaytaramiz
    for k, v in data.items():
        if k.endswith("_response") and isinstance(v, dict):
            return v
    raise PddApiError(f"Kutilmagan javob: {str(data)[:200]}")


def _detail(business: dict, session) -> dict | None:
    base = {"pid": PDD_PID, "custom_parameters": _custom_parameters()}
    res = call("pdd.ddk.goods.detail", {**base, **business}, session)
    items = res.get("goods_details") or []
    return items[0] if items else None


def _search_sign(keyword: str, goods_id: str, session) -> str:
    res = call("pdd.ddk.goods.search", {
        "keyword": keyword, "pid": PDD_PID,
        "custom_parameters": _custom_parameters(), "page_size": 10,
    }, session)
    items = res.get("goods_list") or []
    # Javobda goods_id bo'lsa — aniq moslikni olamiz, aks holda birinchisi
    for it in items:
        if goods_id and str(it.get("goods_id", "")) == goods_id:
            return it.get("goods_sign", "")
    if len(items) == 1 or (items and not goods_id):
        return items[0].get("goods_sign", "")
    if items:
        log.warning("PDD search %d ta natija berdi, birinchisi olinadi", len(items))
        return items[0].get("goods_sign", "")
    return ""


def fetch_goods(url: str, session: requests.Session | None = None) -> dict:
    """Mahsulotning xom (raw) ma'lumotini qaytaradi."""
    s = session or requests.Session()
    goods_id, goods_sign = resolve_ids(url, s)
    if not goods_id and not goods_sign:
        raise PddApiError("Linkdan goods_id topilmadi")

    if goods_sign:
        item = _detail({"goods_sign": goods_sign}, s)
        if item:
            return item

    first_error: Exception | None = None
    try:
        item = _detail({"goods_id_list": [int(goods_id)]}, s)
        if item:
            return item
    except PddApiError as e:
        first_error = e
        log.info("detail goods_id bilan ishlamadi (%s), search orqali urinamiz", e)

    for keyword in (url, goods_id):
        try:
            sign = _search_sign(keyword, goods_id, s)
        except PddApiError as e:
            first_error = first_error or e
            continue
        if sign:
            item = _detail({"goods_sign": sign}, s)
            if item:
                return item
    raise first_error or PddApiError("Mahsulot topilmadi (Jinbao'da sotilmayotgan bo'lishi mumkin)")


def _yuan(fen) -> str:
    try:
        return f"¥{int(fen) / 100:g}"
    except (TypeError, ValueError):
        return ""


def fetch_product(url: str, max_images: int = 12) -> ProductData:
    """Bot uchun: scraper.fetch_product bilan bir xil ProductData qaytaradi."""
    result = ProductData(final_url=url, platform="pinduoduo")
    s = requests.Session()
    try:
        item = fetch_goods(url, s)
    except PddApiError as e:
        result.error = str(e)
        return result

    result.title_zh = (item.get("goods_name") or "").strip()
    result.price_cny = _yuan(item.get("min_group_price"))

    specs: dict[str, str] = {}
    for key, label in (("brand_name", "品牌"), ("mall_name", "店铺"),
                       ("opt_name", "分类"), ("sales_tip", "已售")):
        value = str(item.get(key) or "").strip()
        if value:
            specs[label] = value
    if item.get("min_normal_price"):
        specs["单买价"] = _yuan(item["min_normal_price"])
    result.specs = specs

    urls = list(item.get("goods_gallery_urls") or [])
    if not urls and item.get("goods_image_url"):
        urls = [item["goods_image_url"]]
    images: list[bytes] = []
    for img in dict.fromkeys(urls):  # takrorlar olib tashlanadi, tartib saqlanadi
        if len(images) >= max_images:
            break
        try:
            r = s.get(img, headers={"User-Agent": MOBILE_UA}, timeout=30)
            if r.ok and r.content:
                images.append(r.content)
        except requests.RequestException:
            continue
    result.images = images

    translate_product(result)
    result.ok = bool(result.title or result.images)
    return result
