"""Har bir .py fayl kompilyatsiya bo'ladi: sintaksis xatosi bot.py'da bo'lsa ham testlar ushlaydi (ZIP yangilash kabi)."""
import py_compile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent


class CompileTest(unittest.TestCase):
    def test_all_files_compile(self):
        for path in HERE.glob("*.py"):
            with self.subTest(path.name):
                py_compile.compile(str(path), doraise=True)


if __name__ == "__main__":
    unittest.main()
