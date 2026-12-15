"""Проверка альтернативных источников звука YouTube (одноразовая диагностика).

Зачем: IP хостинга YouTube помечает как робот, и куки не помогают. Тогда звук
надо брать не напрямую, а через чужой сервер («прослойку»), который скачает трек
со своего IP и отдаст нам готовый поток. Так работают Invidious (параметр
local=true), Piped (proxyUrl) и cobalt (status=tunnel).

Модуль ничего не меняет: при старте один раз опрашивает публичные инстансы и
пишет в лог, кто из них отдал поток для проблемного трека. По этой строке видно,
что включать в music.py как запасной путь.
"""
from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

VID = "CzvstajkseA"  # трек, который хост не может разобрать напрямую
DELAY = 25  # ждём, пока поднимется yt_pot и сеть

UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/131.0 Safari/537.36")

# Если список инстансов получить не удастся — пробуем эти адреса.
INVIDIOUS_FALLBACK = [
    "https://inv.nadeko.net",
    "https://invidious.nerdvpn.de",
    "https://iv.melmac.space",
    "https://invidious.jing.rocks",
    "https://inv.us.projectsegfau.lt",
]
COBALT_FALLBACK = [
    "https://cobalt-api.kwiatekmiki.com",
    "https://co.eepy.today",
    "https://api.cobalt.tools",
]
PIPED_FALLBACK = [
    "https://pipedapi.adminforge.de",
    "https://api.piped.private.coffee",
    "https://pipedapi.reallyaweso.me",
]


def _log(text: str) -> None:
    print(f"\U0001F50C yt_alt: {text}", flush=True)


def _req(url: str, data: bytes = None, headers: dict = None, timeout: int = 12):
    h = {"User-Agent": UA, "Accept": "application/json,text/plain,*/*",
         "Accept-Language": "en-US,en;q=0.9"}
    if headers:
        h.update(headers)
    req = urllib.request.Request(url, data=data, headers=h)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.status, r.read(400000)


def _stream_ok(url: str, timeout: int = 12) -> str:
    """Проверяет, что по адресу реально идёт звук (первые 2 КБ)."""
    req = urllib.request.Request(url, headers={"User-Agent": UA,
                                               "Range": "bytes=0-2047"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            head = r.read(2048)
            ctype = r.headers.get("Content-Type") or "?"
            return f"OK {r.status} {ctype} {len(head)} Б"
    except urllib.error.HTTPError as e:
        return f"HTTP {e.code}"
    except Exception as e:
        return f"{type(e).__name__}: {str(e)[:60]}"


def _json(url: str, data: bytes = None, headers: dict = None, timeout: int = 12):
    _status, raw = _req(url, data=data, headers=headers, timeout=timeout)
    return json.loads(raw.decode("utf-8", "replace"))


def _invidious_list() -> list:
    try:
        data = _json("https://api.invidious.io/instances.json?sort_by=health")
    except Exception as e:
        _log(f"invidious: список не получен ({type(e).__name__}: {str(e)[:60]})")
        return INVIDIOUS_FALLBACK
    out = []
    for name, info in data:
        try:
            if info.get("type") != "https" or not info.get("api"):
                continue
            uri = (info.get("uri") or "").rstrip("/")
            if not uri:
                continue
            if info.get("monitor") and info["monitor"].get("uptime", 0) < 80:
                continue
            out.append(uri)
        except Exception:
            continue
        if len(out) >= 6:
            break
    return out or INVIDIOUS_FALLBACK


def _try_invidious(base: str) -> str:
    try:
        data = _json(f"{base}/api/v1/videos/{VID}?fields=adaptiveFormats,title")
    except Exception as e:
        return f"{base}: API {type(e).__name__}: {str(e)[:50]}"
    fmts = [f for f in (data.get("adaptiveFormats") or [])
            if str(f.get("type", "")).startswith("audio/")]
    if not fmts:
        return f"{base}: в ответе нет аудиоформатов"
    fmts.sort(key=lambda f: 0 if f.get("itag") == 140 else 1)
    url = fmts[0].get("url") or ""
    if url.startswith("/"):
        url = base + url
    if not url:
        return f"{base}: пустой адрес потока"
    if "videoplayback" in url and "local=true" not in url:
        url += "&local=true"
    return f"{base}: {_stream_ok(url)}"


def _try_piped(base: str) -> str:
    try:
        data = _json(f"{base}/streams/{VID}")
    except Exception as e:
        return f"{base}: API {type(e).__name__}: {str(e)[:50]}"
    streams = data.get("audioStreams") or []
    if not streams:
        return f"{base}: нет audioStreams"
    url = streams[0].get("proxyUrl") or streams[0].get("url") or ""
    if not url:
        return f"{base}: пустой адрес потока"
    return f"{base}: {_stream_ok(url)}"


def _try_cobalt(base: str) -> str:
    body = json.dumps({"url": f"https://www.youtube.com/watch?v={VID}",
                       "downloadMode": "audio"}).encode()
    try:
        data = _json(base + "/", data=body,
                     headers={"Accept": "application/json",
                              "Content-Type": "application/json"})
    except urllib.error.HTTPError as e:
        return f"{base}: HTTP {e.code} {e.read()[:80].decode('utf-8', 'replace')}"
    except Exception as e:
        return f"{base}: {type(e).__name__}: {str(e)[:50]}"
    status = data.get("status")
    url = data.get("url")
    if status == "tunnel":
        if not url:
            return f"{base}: tunnel без адреса"
        return f"{base}: tunnel {_stream_ok(url)}"
    if status == "redirect":
        return f"{base}: redirect {_stream_ok(url)}" if url else f"{base}: redirect без адреса"
    return f"{base}: {str(data)[:110]}"


def _run() -> None:
    time.sleep(DELAY)
    good = []
    for base in _invidious_list():
        line = _try_invidious(base)
        _log("invidious " + line)
        if "OK 2" in line:
            good.append(line.split(":")[0])
    for base in PIPED_FALLBACK:
        line = _try_piped(base)
        _log("piped " + line)
        if "OK 2" in line:
            good.append(line.split(":")[0])
    for base in COBALT_FALLBACK:
        line = _try_cobalt(base)
        _log("cobalt " + line)
        if "OK 2" in line:
            good.append(line.split(":")[0])
    _log("итог: " + (", ".join(good) if good else "ни одна прослойка не отдала поток"))


def _start() -> None:
    try:
        threading.Thread(target=_run, name="yt_alt_probe", daemon=True).start()
    except Exception as e:  # ни в коем случае не мешать старту бота
        _log(f"не запустилось: {type(e).__name__}: {e}")


_start()
