"""Telegram orqali yangilash: sozlama va baza tegilmaydi, xavfli yo'llar rad etiladi, buzuq kod qo'yilmaydi.
Ishga tushirish: python -m unittest discover -s tests"""
import io
import os
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))

import selfupdate  # noqa: E402


def make_zip(files: dict, top: str = "") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, body in files.items():
            z.writestr(top + name, body)
    return buf.getvalue()


class ApplyTest(unittest.TestCase):
    def setUp(self):
        self.base = Path(tempfile.mkdtemp())
        (self.base / "bot.py").write_bytes(b"x = 1\n")      # baytma-bayt: Windows \n ni \r\n ga aylantirmasin
        (self.base / "store.py").write_bytes(b"same = 1\n")
        (self.base / "config.json").write_text('{"bot_token": "SECRET"}')
        (self.base / "store.json").write_text('{"products": [1]}')
        (self.base / ".env").write_text("BOT_TOKEN=SECRET")
        (self.base / "start_bot.bat").write_text("old loop")

    def apply(self, files, top="", check=False):
        return selfupdate.apply(make_zip(files, top), base=self.base, check=check)

    def test_replaces_changed_keeps_secrets_and_data(self):
        with mock.patch.object(selfupdate, "_bat_running", return_value=True):   # start_bot.bat tsikli ishlayapti
            res = self.apply({"bot.py": "x = 2\n", "store.py": "same = 1\n", "api.py": "y = 1\n",
                              "config.json": "{}", "store.json": "{}", ".env": "BOT_TOKEN=OTHER",
                              ".env.example": "BOT_TOKEN=", "venv/x.py": "", "start_bot.bat": "new loop"})
        self.assertEqual(res["changed"], [".env.example", "api.py", "bot.py"])   # store.py o'zgarmagan
        self.assertEqual(res["kept"], ["start_bot.bat"])                         # ishlayotgan .bat tegilmaydi
        self.assertEqual(res["skipped"], 4)
        self.assertEqual((self.base / "bot.py").read_text(), "x = 2\n")
        self.assertIn("SECRET", (self.base / "config.json").read_text())
        self.assertIn("SECRET", (self.base / ".env").read_text())
        self.assertIn("[1]", (self.base / "store.json").read_text())
        with zipfile.ZipFile(res["backup"]) as z:                                # eski versiya saqlangan
            self.assertEqual(z.read("bot.py"), b"x = 1\n")

    def test_github_archive_folder(self):
        res = self.apply({"bot.py": "x = 3\n"}, top="malstore-bot-main/")
        self.assertEqual(res["changed"], ["bot.py"])

    def test_rejects(self):
        for files in ({"bot.py": "x", "../evil.py": "x"}, {"store.py": "x"}):
            with self.assertRaises(selfupdate.UpdateError):
                self.apply(files)
        with self.assertRaises(selfupdate.UpdateError):
            selfupdate.apply(b"not a zip", base=self.base)
        self.assertEqual((self.base / "bot.py").read_text(), "x = 1\n")

    def test_syntax_error_blocks_update(self):
        with self.assertRaises(selfupdate.UpdateError) as e:
            self.apply({"bot.py": "def broken(:\n"}, check=True)
        self.assertIn("sintaksis", str(e.exception))
        self.assertEqual((self.base / "bot.py").read_text(), "x = 1\n")

    def test_failing_tests_block_update(self):
        bad = {"bot.py": "x = 2\n", "tests/test_x.py":
               "import unittest\nclass T(unittest.TestCase):\n    def test_a(self):\n        self.assertEqual(1, 2)\n"}
        with self.assertRaises(selfupdate.UpdateError) as e:
            self.apply(bad, check=True)
        self.assertIn("testlar o'tmadi", str(e.exception))
        self.assertEqual((self.base / "bot.py").read_text(), "x = 1\n")

    def test_good_update_with_tests(self):
        good = {"bot.py": "x = 2\n", "tests/test_x.py":
                "import unittest\nclass T(unittest.TestCase):\n    def test_a(self):\n        self.assertTrue(True)\n"}
        res = self.apply(good, check=True)
        self.assertIn("testlar o'tdi", res["check"])


class RailwayTest(unittest.TestCase):
    def test_detect(self):
        with mock.patch.dict(os.environ, {"RAILWAY_ENVIRONMENT": "production"}):
            self.assertTrue(selfupdate.on_railway())


class TaskModeTest(unittest.TestCase):
    """Windows vazifasi (server_setup.bat): start_bot.bat ishlamaydi, botni malstore_loop.ps1 aylantiradi."""
    BASE = Path(r"C:\Users\X\malstore-bot")
    MARK = (r'"C:\WINDOWS\system32\cmd.exe" /c "set "MALSTORE_LOOP_OF=C:\Users\X\malstore-bot\start_bot.bat" '
            r'& venv\Scripts\python.exe bot.py >> bot.log 2>&1"')
    LOOP = r'C:\WINDOWS\system32\cmd.exe /c ""C:\Users\X\malstore-bot\start_bot.bat" "'

    def test_restart_plan_in_task(self):
        with mock.patch.dict(os.environ, {"MALSTORE_LOOP": "task"}):
            self.assertEqual(selfupdate.restart_plan(self.BASE), "loop")   # o'zimiz yoqmaymiz — tsikl yoqadi

    def test_loop_mark_is_a_loop_but_not_a_running_bat(self):
        if os.name != "nt":
            self.skipTest("faqat Windows")
        with mock.patch.object(selfupdate, "_cmd_lines", return_value=[self.MARK]):
            self.assertTrue(selfupdate._loop_running(self.BASE))             # eski usulda ham tsikl ko'rinadi
            self.assertFalse(selfupdate._bat_running(self.BASE, "start_bot.bat"))   # demak, uni yangilash mumkin
        with mock.patch.object(selfupdate, "_cmd_lines", return_value=[self.LOOP]):
            self.assertTrue(selfupdate._bat_running(self.BASE, "start_bot.bat"))
        with mock.patch.object(selfupdate, "_cmd_lines", return_value=None):  # bilib bo'lmadi — tegmaymiz
            self.assertTrue(selfupdate._bat_running(self.BASE, "start_bot.bat"))

    def test_bat_replaced_when_not_running(self):
        base = Path(tempfile.mkdtemp())
        (base / "bot.py").write_bytes(b"x = 1\n")
        (base / "start_bot.bat").write_bytes(b"old loop")
        with mock.patch.object(selfupdate, "_bat_running", return_value=False):
            res = selfupdate.apply(make_zip({"bot.py": "x = 2\n", "start_bot.bat": "new loop"}), base=base, check=False)
        self.assertEqual(res["kept"], [])
        self.assertEqual((base / "start_bot.bat").read_bytes(), b"new loop")


class InstanceTest(unittest.TestCase):
    def test_second_copy_waits(self):
        import subprocess
        import instance
        path = Path(tempfile.mkdtemp()) / "bot.lock"
        holder = subprocess.Popen(
            [sys.executable, "-c", "import sys,time; sys.path.insert(0, sys.argv[1]); import instance; "
             "instance.acquire(__import__('pathlib').Path(sys.argv[2]), wait=False) and print('locked', flush=True); "
             "time.sleep(3)", str(HERE), str(path)], stdout=subprocess.PIPE, text=True)
        self.addCleanup(holder.kill)
        self.assertEqual(holder.stdout.readline().strip(), "locked")
        self.assertFalse(instance.acquire(path, wait=False))   # birinchi nusxa ishlayapti — ikkinchisi kutadi
        holder.wait(timeout=20)
        self.assertTrue(instance.acquire(path, wait=False))    # birinchisi to'xtadi — ishni davom ettiramiz
        instance._held.close()


if __name__ == "__main__":
    unittest.main()
