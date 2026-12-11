"""Запасной путь для музыки, когда YouTube не пускает бота.

YouTube на запросы с IP хостинга отвечает «Sign in to confirm you're not a bot».
Если куки отозваны или их нет, основной разбор из cogs/music.py не справляется.
Этот модуль подключается к music.py при старте (отдельный ког, music.py не правится) и:

1. выбрасывает вшитые куки из репозитория (они были выложены публично, Google их
   отзывает) и удаляет старый сгенерированный yt_cookies.txt;
2. если YouTube не отдал трек, ищет его на SoundCloud: для ссылки на YouTube название
   берём через oEmbed (он работает без входа), для обычного поиска ищем по тексту.

Свои куки кладутся файлом cookies.txt рядом с main.py (Files на хостинге), не в git.
"""
from __future__ import annotations

import json
import os
import re
import time
import urllib.parse
import urllib.request

_NOISE = re.compile(
    r"[\(\[\{][^\)\]\}]*(official|video|audio|lyric|клип|4k|hd|hq|mv|remaster|"
    r"visuali[sz]er|премьера|текст|music)[^\)\]\}]*[\)\]\}]",
    re.I,
)


def _clean(title: str) -> str:
    t = _NOISE.sub(" ", title or "")
    t = re.sub(r"\s+", " ", t).strip(" -–—|")
    return t or (title or "").strip()


def _yt_query(url: str) -> str:
    """Название трека по ссылке YouTube через oEmbed (без входа в аккаунт)."""
    api = "https://www.youtube.com/oembed?format=json&url=" + urllib.parse.quote(url, safe="")
    req = urllib.request.Request(api, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=8) as resp:
        data = json.loads(resp.read().decode("utf-8", "replace"))
    title = _clean(data.get("title") or "")
    author = re.sub(r"\s*-\s*topic\s*$", "", data.get("author_name") or "", flags=re.I).strip()
    if author and " - " not in title and author.lower() not in title.lower():
        title = f"{author} {title}"
    return title


def _query_from(target: str) -> str:
    """Что искать на SoundCloud. Пусто — искать нечего."""
    target = (target or "").strip()
    if target.lower().startswith("ytsearch"):
        return target.split(":", 1)[1].strip() if ":" in target else ""
    if target.lower().startswith(("http://", "https://")):
        try:
            return _yt_query(target)
        except Exception:
            return ""
    return target


def _soundcloud(query: str, music) -> dict | None:
    import yt_dlp

    opts = {
        "format": "bestaudio/best",
        "noplaylist": True, "quiet": True, "no_warnings": True,
        "skip_download": True, "socket_timeout": 15, "cachedir": False,
        "retries": 2,
    }
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info("scsearch3:" + query, download=False)

    entries = [e for e in ((info or {}).get("entries") or []) if e]
    if not entries and info and info.get("formats"):
        entries = [info]

    # Сначала полноценные треки: у платных на SoundCloud бывает 30-секундная нарезка.
    entries.sort(key=lambda e: 0 if (e.get("duration") or 0) >= 60 else 1)
    for e in entries:
        stream = music._pick_stream(e)
        if stream:
            return {
                "title": (e.get("title") or query)[:120],
                "stream_url": stream,
                "webpage_url": e.get("webpage_url") or e.get("original_url") or "",
                "duration": e.get("duration"),
                "thumbnail": e.get("thumbnail"),
                "ts": time.time(),
            }
    return None


def _log(music, text: str) -> None:
    try:
        music._log(text)
    except Exception:
        print(f"[yt_fallback] {text}", flush=True)


def _install(music) -> None:
    if getattr(music, "_YT_FALLBACK_INSTALLED", False):
        return

    # Вшитые куки из репозитория больше не используем.
    music._write_embedded_cookies = lambda: ""
    stale = os.path.join(music.BASE_DIR, "yt_cookies.txt")
    try:
        if os.path.exists(stale):
            os.remove(stale)
    except OSError:
        pass
    try:
        music.COOKIES_FILE = music._find_cookies()
    except Exception:
        pass

    original = music._resolve_sync

    def _resolve_with_fallback(target: str) -> dict:
        try:
            return original(target)
        except Exception as err:
            query = _query_from(target)
            if not query:
                raise
            track = None
            try:
                track = _soundcloud(query, music)
            except Exception as e2:
                _log(music, f"SoundCloud тоже не дал трек «{query[:60]}»: {str(e2)[:150]}")
            if track:
                _log(music, f"YouTube не пустил — играю с SoundCloud: «{track['title']}»")
                return track
            raise err

    music._resolve_sync = _resolve_with_fallback
    music._YT_FALLBACK_INSTALLED = True


def setup(bot):
    try:
        from cogs import music
    except Exception as e:
        print(f"⚠️ yt_fallback: не удалось подключиться к музыке: {e}", flush=True)
        return
    _install(music)
    print("🎵 yt_fallback: запасной поиск на SoundCloud включён", flush=True)
