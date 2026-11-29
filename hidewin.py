"""Qora oynasiz ishlash (Windows): xodimlar bot oynasini ko'rmaydi va tasodifan yopib qo'ymaydi.

hide_console() — start_bot.bat orqali yoqilgan bo'lsa (yorliq, qo'lda), o'z oynasini yashiradi. Oyna .bat tsikli
bilan umumiy, shuning uchun butunlay yashirinadi. Terminalda qo'lda `python bot.py` (chiqish ekranga) — tegilmaydi;
MALSTORE_SHOW_WINDOW=1 — oyna qoladi.
fix_startup_shortcut() — Avtostart'dagi eski "MalStore Bot" yorlig'i start_bot.bat'ni oyna bilan ochardi:
uni start_hidden.vbs (oynasiz) ga o'tkazadi."""
from __future__ import annotations

import logging
import os
import subprocess
import sys
from pathlib import Path

log = logging.getLogger("malstore-bot.hidewin")
BASE = Path(__file__).resolve().parent
NOWIN = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def hide_console() -> bool:
    if os.name != "nt" or os.getenv("MALSTORE_SHOW_WINDOW") == "1":
        return False
    try:
        if sys.stdout is not None and sys.stdout.isatty():   # terminalda qo'lda ishga tushirilgan
            return False
        import ctypes
        hwnd = ctypes.windll.kernel32.GetConsoleWindow()
        if hwnd:
            ctypes.windll.user32.ShowWindow(hwnd, 0)   # SW_HIDE
        return bool(hwnd)
    except Exception:  # noqa: BLE001
        return False


FIX_LNK = r"""
$p = Join-Path ([Environment]::GetFolderPath('Startup')) 'MalStore Bot.lnk'
if (-not (Test-Path -LiteralPath $p)) { 'none'; exit }
$ws = New-Object -ComObject WScript.Shell; $s = $ws.CreateShortcut($p)
if ($s.TargetPath -like '*wscript.exe') { 'ok'; exit }
$s.TargetPath = Join-Path $env:SystemRoot 'System32\wscript.exe'
$s.Arguments = [char]34 + $env:MALSTORE_VBS + [char]34
$s.WorkingDirectory = $env:MALSTORE_ROOT
$s.WindowStyle = 1
$s.Save(); 'fixed'
"""


def fix_startup_shortcut(base: Path = BASE) -> str | None:
    """'fixed' — yorliq oynasiz ishga tushirishga o'tkazildi, 'ok' — allaqachon oynasiz, 'none' — yorliq yo'q."""
    vbs = base / "start_hidden.vbs"
    if os.name != "nt" or not vbs.exists():
        return None
    try:
        r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", FIX_LNK],
                           capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30,
                           creationflags=NOWIN,
                           env={**os.environ, "MALSTORE_VBS": str(vbs), "MALSTORE_ROOT": str(base)})
    except Exception as e:  # noqa: BLE001
        log.warning("Avtostart yorlig'i tekshirilmadi: %s", e)
        return None
    res = ((r.stdout or "").strip().splitlines() or [""])[-1]
    if res == "fixed":
        log.info("Avtostart yorlig'i oynasiz ishga tushirishga o'tkazildi (start_hidden.vbs)")
    return res or None
