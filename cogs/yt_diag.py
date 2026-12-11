"""Диагностика YouTube: один раз после старта показывает, что отвечает YouTube.

Прогоняет проверочное видео через клиентов, которым нужен PO-токен (web, mweb, tv,
web_safari), с куки и без, и печатает в консоль короткую сводку строк «🔍 yt_diag:».
Ничего не скачивает и ничего не меняет. Нужна только чтобы понять, почему YouTube не
отдаёт форматы. Положи в cogs/yt_diag.py, после диагностики файл можно удалить.
"""
from __future__ import annotations

import os
import threading
import time

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TEST_URL = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
DELAY = 45  # ждём, пока yt_pot поднимет сервер токенов
KEYS = ("pot", "po token", "provider", "js runtime", "jsc", "challenge", "sign in",
        "not a bot", "format", "player api", "login", "unavailable")


def _log(text: str) -> None:
    print(f"🔍 yt_diag: {text}", flush=True)


class _Buf:
    def __init__(self):
        self.lines = []

    def debug(self, m):
        self.lines.append(str(m))

    info = debug

    def warning(self, m):
        self.lines.append("W: " + str(m))

    def error(self, m):
        self.lines.append("E: " + str(m))


_SEEN = set()
_SKIP = ("params:", "script path", "server_home", "cache spec", "cache providers")


def _attempt(tag: str, extra: dict) -> None:
    import yt_dlp
    buf = _Buf()
    opts = {"verbose": True, "logger": buf, "skip_download": True, "quiet": True,
            "noplaylist": True, "socket_timeout": 15, "retries": 1, "cachedir": False,
            "format": "bestaudio/best"}
    opts.update(extra)
    result = ""
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(TEST_URL, download=False)
        fm = (info or {}).get("formats") or []
        result = f"ОК, форматов: {len(fm)}"
    except Exception as e:
        result = "ошибка: " + str(e).replace("\n", " ")[:160]
    _log(f"[{tag}] {result}")
    shown = 0
    for line in buf.lines:
        low = line.lower()
        if any(k in low for k in _SKIP) or line in _SEEN:
            continue
        if any(k in low for k in KEYS) and shown < 8:
            _SEEN.add(line)
            _log(f"    {line[:700] if 'error solving' in low or 'sabr' in low else line[:170]}")
            shown += 1


def _run() -> None:
    try:
        time.sleep(DELAY)
        cookie = ""
        for name in ("cookies.txt", "www.youtube.com_cookies.txt"):
            p = os.path.join(BASE_DIR, name)
            if os.path.isfile(p):
                cookie = p
                break
        _log(f"старт, куки: {'есть' if cookie else 'нет'}")
        for clients in (["web"], ["mweb"], ["tv"], ["web_safari"]):
            ea = {"extractor_args": {"youtube": {"player_client": clients}}}
            if cookie:
                _attempt(f"{clients[0]}+куки", dict(ea, cookiefile=cookie))
            _attempt(f"{clients[0]}", ea)
        _log("конец диагностики")
    except Exception as e:
        _log(f"сбой диагностики: {e}")


def setup(bot):
    threading.Thread(target=_run, name="yt_diag", daemon=True).start()
