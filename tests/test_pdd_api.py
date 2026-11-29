"""Pinduoduo (Jinbao API): linkdan goods_id ajratish, imzo, detail/search zanjiri."""
import hashlib
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
os.environ.setdefault("DATA_DIR", tempfile.mkdtemp())
os.environ["PDD_CLIENT_ID"] = "cid"
os.environ["PDD_CLIENT_SECRET"] = "sec"
os.environ["PDD_PID"] = "1_2"

# Lokal muhitda bo'lmasligi mumkin bo'lgan kutubxonalar — testga kerak emas
for name, attrs in (
    ("playwright", {}), ("playwright.sync_api", {"sync_playwright": None}),
    ("deep_translator", {"MyMemoryTranslator": None}),
):
    try:
        __import__(name)
    except ImportError:
        sys.modules[name] = types.SimpleNamespace(**attrs)
try:
    import requests  # noqa: F401
except ImportError:
    class _ReqExc(Exception):
        pass
    sys.modules["requests"] = types.SimpleNamespace(Session=object, RequestException=_ReqExc)

import pdd_api  # noqa: E402
import scraper  # noqa: E402

scraper.translate_product = lambda result: setattr(result, "title", result.title_zh)
pdd_api.translate_product = scraper.translate_product


class Resp:
    def __init__(self, data=None, content=b"", ok=True):
        self._data, self.content, self.ok = data, content, ok

    def json(self):
        return self._data


class FakeSession:
    """API so'rovlariga `handler(params)` orqali javob beradi, rasmlarga bayt qaytaradi."""

    def __init__(self, handler):
        self.handler, self.calls = handler, []

    def post(self, url, data, timeout):
        self.calls.append(dict(data))
        return Resp(self.handler(data))

    def get(self, url, headers=None, timeout=None, allow_redirects=True):
        return Resp(content=b"img:" + url.encode())


ITEM = {"goods_name": "纯棉T恤", "min_group_price": 1990, "min_normal_price": 2590,
        "mall_name": "某某店", "goods_gallery_urls": ["https://img/1.jpg", "https://img/1.jpg", "https://img/2.jpg"],
        "goods_sign": "SIGN_abcdefghij"}


class LinkTest(unittest.TestCase):
    def test_extract_from_share_text(self):
        text = "【拼多多】纯棉T恤 https://mobile.yangkeduo.com/goods.html?goods_id=603547624405&_x=1，快来"
        url = pdd_api.extract_pdd_url(text)
        self.assertTrue(url.endswith("_x=1"))
        self.assertEqual(pdd_api.parse_ids(url), ("603547624405", ""))

    def test_not_pdd(self):
        self.assertIsNone(pdd_api.extract_pdd_url("https://dewu.com/x?y=1"))
        self.assertFalse(pdd_api.is_pdd_link("https://evilpinduoduo.com.attacker.io/"))

    def test_login_redirect_and_goods_sign(self):
        login = ("https://mobile.yangkeduo.com/login.html?from=https%3A%2F%2Fmobile.yangkeduo.com"
                 "%2Fgoods.html%3Fgoods_id%3D603547624405&refer_page_name=goods_detail")
        self.assertEqual(pdd_api.parse_ids(login)[0], "603547624405")
        jb = "https://mobile.yangkeduo.com/duo_coupon_landing.html?goods_sign=E9X2abcDEF_JQ&pid=1_2"
        self.assertEqual(pdd_api.parse_ids(jb)[1], "E9X2abcDEF_JQ")


class SignTest(unittest.TestCase):
    def test_sign(self):
        params = {"type": "pdd.ddk.goods.detail", "client_id": "cid", "timestamp": "100"}
        expected = hashlib.md5(b"secclient_idcidtimestamp100typepdd.ddk.goods.detailsec").hexdigest().upper()
        self.assertEqual(pdd_api.sign_params(params, "sec"), expected)
        self.assertEqual(pdd_api.sign_params({**params, "sign": "x"}, "sec"), expected)


class FetchTest(unittest.TestCase):
    URL = "https://mobile.yangkeduo.com/goods.html?goods_id=603547624405"

    def test_detail_by_goods_id(self):
        s = FakeSession(lambda p: {"goods_detail_response": {"goods_details": [ITEM]}})
        item = pdd_api.fetch_goods(self.URL, s)
        self.assertEqual(item["goods_name"], "纯棉T恤")
        self.assertEqual(s.calls[0]["goods_id_list"], "[603547624405]")
        self.assertEqual(s.calls[0]["pid"], "1_2")
        self.assertIn("sign", s.calls[0])

    def test_fallback_to_search(self):
        def handler(p):
            if p["type"] == "pdd.ddk.goods.detail" and "goods_id_list" in p:
                return {"error_response": {"error_code": 50001, "error_msg": "goods_id 不再支持"}}
            if p["type"] == "pdd.ddk.goods.search":
                return {"goods_search_response": {"goods_list": [{"goods_sign": "SIGN_abcdefghij"}]}}
            assert p["goods_sign"] == "SIGN_abcdefghij"
            return {"goods_detail_response": {"goods_details": [ITEM]}}
        s = FakeSession(handler)
        self.assertEqual(pdd_api.fetch_goods(self.URL, s)["goods_sign"], "SIGN_abcdefghij")
        self.assertEqual([c["type"] for c in s.calls],
                         ["pdd.ddk.goods.detail", "pdd.ddk.goods.search", "pdd.ddk.goods.detail"])

    def test_sign_case_retry(self):
        def handler(p):
            if p["sign"].isupper():
                return {"error_response": {"error_code": 10002, "error_msg": "sign error"}}
            return {"goods_detail_response": {"goods_details": [ITEM]}}
        s = FakeSession(handler)
        pdd_api.fetch_goods(self.URL, s)
        self.assertEqual(len(s.calls), 2)

    def test_product_data(self):
        orig = pdd_api.requests.Session
        pdd_api.requests.Session = lambda: FakeSession(
            lambda p: {"goods_detail_response": {"goods_details": [ITEM]}})
        try:
            product = pdd_api.fetch_product(self.URL, max_images=5)
        finally:
            pdd_api.requests.Session = orig
        self.assertTrue(product.ok)
        self.assertEqual(product.platform, "pinduoduo")
        self.assertEqual(product.price_cny, "¥19.9")
        self.assertEqual(product.specs["单买价"], "¥25.9")
        self.assertEqual(product.specs["店铺"], "某某店")
        self.assertEqual(len(product.images), 2)  # takror rasm olib tashlandi


if __name__ == "__main__":
    unittest.main()
