import os
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import hidewin  # noqa: E402


class HideWinTest(unittest.TestCase):
    def test_show_window_env_keeps_console(self):
        with mock.patch.dict(os.environ, {"MALSTORE_SHOW_WINDOW": "1"}):
            self.assertFalse(hidewin.hide_console())

    def test_terminal_run_keeps_console(self):
        """Terminalda qo'lda `python bot.py` (chiqish ekranga) — oyna yashirilmaydi."""
        fake = mock.Mock()
        fake.isatty.return_value = True
        with mock.patch.object(hidewin.sys, "stdout", fake), mock.patch.dict(os.environ, {"MALSTORE_SHOW_WINDOW": ""}):
            self.assertFalse(hidewin.hide_console())

    def test_hidden_launcher(self):
        """start_hidden.vbs start_bot.bat'ni yashirin (0) yoqadi; cmd qatorida .bat nomi bor — update.bat uni taniydi."""
        vbs = (hidewin.BASE / "start_hidden.vbs").read_text(encoding="utf-8")
        self.assertIn("\start_bot.bat", vbs)
        self.assertRegex(vbs, r"sh\.Run .*, 0, False")


if __name__ == "__main__":
    unittest.main()
