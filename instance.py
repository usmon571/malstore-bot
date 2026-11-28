"""Botning bitta nusxasi: ikki nusxa bir vaqtda Telegram'dan xabar so'rasa, bir-biriga xalaqit beradi (Conflict),
sayt porti esa faqat bittasida ochiladi. Ikkinchi nusxa (masalan, Windows vazifasi + qo'lda start_bot.bat)
birinchisi to'xtashini kutadi va keyin ishni o'zi davom ettiradi."""
from __future__ import annotations

import logging
import os
import time
from pathlib import Path

log = logging.getLogger("malstore-bot.instance")
_held = None   # qulf fayli jarayon tugaguncha ochiq turadi


def acquire(path: Path, wait: bool = True, poll: float = 30.0) -> bool:
    """Qulfni olish. wait=False — darhol javob (olindi / boshqa nusxa ishlayapti)."""
    global _held
    f = open(path, "a+")
    warned = False
    while True:
        try:
            f.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            _held = f
            if warned:
                log.info("birinchi nusxa to'xtadi — ishni men davom ettiraman")
            return True
        except OSError:
            if not wait:
                f.close()
                return False
            if not warned:
                log.warning("botning boshqa nusxasi ishlayapti — u to'xtashini kutaman")
                warned = True
            time.sleep(poll)
