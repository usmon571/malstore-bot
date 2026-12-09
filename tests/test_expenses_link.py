"""Xarajatlar boti bilan bog'lanish: buyurtma holatidan qaysi pul yozuvlari ketadi, xatolarda nima bo'ladi."""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
os.environ.setdefault("DATA_DIR", tempfile.mkdtemp())

import expenses_link  # noqa: E402

ORDER = {"no": 12, "product_id": "p1", "variant": "Qora", "size": "42",
         "price": "1 250 000 so'm", "prepay": "870 000 so'm"}
PRODUCT = {"title": "Nike Dunk", "base_prices": {"Qora": "870 000 so'm"}}
CARGO = {**PRODUCT, "cargo_prices": {"Qora": "95 000 so'm"}}


class EventsTest(unittest.TestCase):
    def test_amount(self):
        self.assertEqual(expenses_link.uzs("1 250 000 so'm"), 1_250_000)
        self.assertEqual(expenses_link.uzs("—"), 0)

    def test_paid_and_delivered(self):
        ev = expenses_link.events(ORDER, PRODUCT, "tasdiq")["events"]
        self.assertEqual([(e["id"], e["kind"], e["amount"]) for e in ev],
                         [("malstore:12:prepay", "inc", 870_000), ("malstore:12:goods", "exp", 870_000)])
        ev = expenses_link.events(ORDER, PRODUCT, "topshirildi")["events"]
        self.assertEqual(ev[-1]["id"], "malstore:12:rest")
        self.assertEqual(ev[-1]["amount"], 380_000)                    # narx − oldindan to'lov
        self.assertIn("Nike Dunk Qora 42", ev[0]["note"])

    def test_without_cost_and_cancel(self):
        ev = expenses_link.events(ORDER, {"title": "X"}, "tasdiq")["events"]   # tannarx yo'q — faqat daromad
        self.assertEqual([e["id"] for e in ev], ["malstore:12:prepay"])
        self.assertEqual(expenses_link.events(ORDER, PRODUCT, "bekor"), {"cancel": "malstore:12:"})
        self.assertEqual(expenses_link.events(ORDER, PRODUCT, "yangi"), {})

    def test_cargo(self):
        ev = expenses_link.events(ORDER, CARGO, "tasdiq")["events"]
        self.assertEqual(ev[-1], {"id": "malstore:12:cargo", "kind": "exp", "amount": 95_000,
                                  "category": "Доставка и карго", "merchant": "MalStore #12",
                                  "note": "kargo · Nike Dunk Qora 42"})


class SendTest(unittest.TestCase):
    def setUp(self):
        expenses_link.clear_link()
        expenses_link._save_outbox([])

    def test_not_linked(self):
        self.assertEqual(expenses_link.send({"events": [1]}), "")

    def test_results(self):
        expenses_link.set_link("KEY")
        with mock.patch.object(expenses_link.requests, "post", return_value=mock.Mock(status_code=200)) as post:
            self.assertEqual(expenses_link.send({"cancel": "malstore:1:"}), "ok")
        self.assertEqual(post.call_args.kwargs["headers"], {"X-Key": "KEY"})
        self.assertTrue(post.call_args.args[0].startswith("http://127.0.0.1:8090/api/business"))
        with mock.patch.object(expenses_link.requests, "post", return_value=mock.Mock(status_code=401)):
            self.assertIn("kalit", expenses_link.send({"cancel": "malstore:1:"}))
        self.assertEqual(len(expenses_link.outbox()), 1)               # kalit yangilanguncha navbatda kutadi
        expenses_link._save_outbox([])
        with mock.patch.object(expenses_link.requests, "post",
                               side_effect=expenses_link.requests.ConnectionError("down")):
            self.assertEqual(expenses_link.send({"cancel": "malstore:1:"}), "queued")
        self.assertEqual(expenses_link.outbox(), [{"cancel": "malstore:1:"}])

    def test_outbox_keeps_order_and_delivers_later(self):
        expenses_link.set_link("KEY")
        down = expenses_link.requests.ConnectionError("down")
        with mock.patch.object(expenses_link.requests, "post", side_effect=down):
            self.assertEqual(expenses_link.send({"events": ["a"]}), "queued")
            self.assertEqual(expenses_link.send({"cancel": "malstore:1:"}), "queued")
        sent = []
        ok = lambda url, json, headers, timeout: sent.append(json) or mock.Mock(status_code=200)  # noqa: E731
        with mock.patch.object(expenses_link.requests, "post", side_effect=ok):
            self.assertEqual(expenses_link.send({"events": ["b"]}), "ok")   # avval navbatdagilar, keyin yangisi
        self.assertEqual(sent, [{"events": ["a"]}, {"cancel": "malstore:1:"}, {"events": ["b"]}])
        self.assertEqual(expenses_link.outbox(), [])

    def test_rejected_is_not_retried(self):
        expenses_link.set_link("KEY")
        with mock.patch.object(expenses_link.requests, "post", return_value=mock.Mock(status_code=400, text="x")):
            self.assertIn("rad etdi", expenses_link.send({"events": ["bad"]}))
        self.assertEqual(expenses_link.outbox(), [])


if __name__ == "__main__":
    unittest.main()
