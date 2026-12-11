"""Бесплатный прокси для YouTube через Cloudflare WARP (без root, без платных прокси).

YouTube банит IP хостингов, поэтому запросы к нему идут через WARP: другой IP, обычно
не помеченный как робот. Как это устроено:

1. Скачиваем с GitHub два маленьких бинарника: wgcf (регистрирует бесплатный WARP-ключ)
   и wireproxy (поднимает локальный прокси поверх WireGuard, прав root не нужно).
2. Регистрируемся один раз, ключ лежит в папке .warp рядом с main.py.
3. Запускаем wireproxy: SOCKS5 на 127.0.0.1:40000 и HTTP на 127.0.0.1:40001.
4. Ставим YT_PROXY=socks5h://127.0.0.1:40000: бот сам читает его и ведёт yt-dlp через WARP.
5. Ссылка на звук у YouTube привязана к IP, поэтому ffmpeg тоже должен ходить через
   прокси. Для адресов googlevideo.com добавляем ему -http_proxy.

Если YT_PROXY уже задан в .env, ког ничего не трогает.
Положи файл в cogs/yt_warp.py и перезапусти бота. Нужен Linux и доступ хостинга
к github.com и cloudflareclient.com. Папку .warp в git не добавляй.
"""
from __future__ import annotations

import atexit
import io
import json
import os
import platform
import socket
import stat
import subprocess
import sys
import tarfile
import threading
import time
import urllib.request

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WARP_DIR = os.path.join(BASE_DIR, ".warp")
SOCKS_PORT = 40000
HTTP_PORT = 40001

REPOS = {
    "wgcf": ["ViRb3/wgcf"],
    # у wireproxy репозиторий переезжал, пробуем по очереди
    "wireproxy": ["windtf/wireproxy", "pufferffish/wireproxy", "whyvl/wireproxy"],
}
_SKIP_EXT = (".sha256", ".sha1", ".md5", ".txt", ".sig", ".pem", ".sbom", ".json", ".md")

_proc = None


def _log(text: str) -> None:
    print(f"🌐 yt_warp: {text}", flush=True)


def _arch() -> str:
    m = platform.machine().lower()
    if m in ("x86_64", "amd64"):
        return "amd64"
    if m in ("aarch64", "arm64"):
        return "arm64"
    return ""


def _port_open(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1.5):
            return True
    except OSError:
        return False


def _http_get(url: str, timeout: int = 40) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (yt_warp)"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def _pick_asset(assets: list, arch: str) -> str:
    """Ссылка на нужный бинарник из списка файлов релиза."""
    tokens = ("amd64", "x86_64") if arch == "amd64" else ("arm64", "aarch64")
    best = ""
    for a in assets:
        name = (a.get("name") or "").lower()
        if "linux" not in name or name.endswith(_SKIP_EXT):
            continue
        if any(t in name for t in tokens):
            best = a.get("browser_download_url") or ""
            if best:
                return best
    return best


def _extract_binary(data: bytes, url: str, tool: str) -> bytes:
    """Из tar.gz достаёт сам бинарник, иначе файл и есть бинарник."""
    if url.lower().endswith((".tar.gz", ".tgz")):
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
            for member in tar.getmembers():
                base = os.path.basename(member.name).lower()
                if member.isfile() and base.startswith(tool):
                    f = tar.extractfile(member)
                    if f:
                        return f.read()
        raise RuntimeError(f"в архиве нет {tool}")
    return data


def _fetch_tool(tool: str, arch: str) -> str:
    path = os.path.join(WARP_DIR, tool)
    if os.path.isfile(path) and os.access(path, os.X_OK):
        return path
    last = None
    for repo in REPOS[tool]:
        try:
            api = f"https://api.github.com/repos/{repo}/releases/latest"
            rel = json.loads(_http_get(api).decode("utf-8", "replace"))
            url = _pick_asset(rel.get("assets") or [], arch)
            if not url:
                last = RuntimeError(f"{repo}: нет файла под linux/{arch}")
                continue
            _log(f"качаю {tool} ({repo} {rel.get('tag_name', '')})…")
            blob = _extract_binary(_http_get(url, timeout=120), url, tool)
            with open(path, "wb") as f:
                f.write(blob)
            os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
            return path
        except Exception as e:  # пробуем следующий репозиторий
            last = e
    raise RuntimeError(f"не удалось скачать {tool}: {last}")


def _ensure_profile(wgcf: str) -> str:
    profile = os.path.join(WARP_DIR, "wgcf-profile.conf")
    if os.path.isfile(profile):
        return profile
    if not os.path.isfile(os.path.join(WARP_DIR, "wgcf-account.toml")):
        _log("регистрирую бесплатный WARP-ключ…")
        r = subprocess.run([wgcf, "register", "--accept-tos"], cwd=WARP_DIR,
                           capture_output=True, text=True, timeout=90)
        if r.returncode != 0:
            raise RuntimeError(f"wgcf register: {(r.stderr or r.stdout).strip()[-200:]}")
    r = subprocess.run([wgcf, "generate"], cwd=WARP_DIR,
                       capture_output=True, text=True, timeout=60)
    if r.returncode != 0 or not os.path.isfile(profile):
        raise RuntimeError(f"wgcf generate: {(r.stderr or r.stdout).strip()[-200:]}")
    return profile


def _build_config(profile_text: str) -> str:
    text = profile_text.rstrip() + "\n"
    return (f"{text}\n[Socks5]\nBindAddress = 127.0.0.1:{SOCKS_PORT}\n"
            f"\n[http]\nBindAddress = 127.0.0.1:{HTTP_PORT}\n")


def _start_wireproxy(wireproxy: str, profile: str) -> None:
    global _proc
    conf = os.path.join(WARP_DIR, "wireproxy.conf")
    with open(profile, "r", encoding="utf-8") as f:
        cfg = _build_config(f.read())
    with open(conf, "w", encoding="utf-8") as f:
        f.write(cfg)
    log = open(os.path.join(WARP_DIR, "wireproxy.log"), "ab")
    _proc = subprocess.Popen([wireproxy, "-c", conf], cwd=WARP_DIR,
                             stdout=log, stderr=log, stdin=subprocess.DEVNULL)
    atexit.register(_stop)
    for _ in range(30):
        if _port_open(SOCKS_PORT):
            return
        if _proc.poll() is not None:
            try:
                with open(os.path.join(WARP_DIR, "wireproxy.log"), "rb") as lf:
                    tail = lf.read()[-500:].decode("utf-8", "replace").strip()
            except Exception:
                tail = ""
            raise RuntimeError(f"wireproxy сразу завершился (код {_proc.returncode}): {tail}")
        time.sleep(0.5)
    raise RuntimeError("wireproxy не открыл порт за 15 секунд")


def _stop() -> None:
    try:
        if _proc and _proc.poll() is None:
            _proc.terminate()
    except Exception:
        pass


def _check_warp() -> str:
    """Что видит Cloudflare: warp=on значит, что трафик действительно идёт через WARP."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler(
        {"https": f"http://127.0.0.1:{HTTP_PORT}", "http": f"http://127.0.0.1:{HTTP_PORT}"}))
    with opener.open("https://www.cloudflare.com/cdn-cgi/trace", timeout=20) as r:
        body = r.read().decode("utf-8", "replace")
    info = dict(line.split("=", 1) for line in body.splitlines() if "=" in line)
    return f"warp={info.get('warp', '?')}, ip={info.get('ip', '?')}"


def _patch_ffmpeg(music) -> None:
    """Ссылка YouTube привязана к IP, откуда её получили. ffmpeg идёт тем же путём."""
    if getattr(music, "_WARP_FFMPEG_PATCHED", False):
        return
    original = music._before_options

    def _with_proxy(source, at=0):
        base = original(source, at)
        if "googlevideo.com" in str(source):
            extra = f"-http_proxy http://127.0.0.1:{HTTP_PORT}"
            return f"{base} {extra}" if base else extra
        return base

    music._before_options = _with_proxy
    music._WARP_FFMPEG_PATCHED = True


def _run(bot) -> None:
    try:
        if (os.getenv("YT_PROXY") or "").strip():
            _log("YT_PROXY уже задан в .env: WARP не нужен, пропускаю")
            return
        if not sys.platform.startswith("linux"):
            _log("WARP-ког рассчитан на Linux-хостинг, на этой системе пропускаю "
                 "(дома с обычным IP он не нужен)")
            return
        arch = _arch()
        if not arch:
            _log(f"архитектура {platform.machine()} не поддерживается, пропускаю")
            return
        os.makedirs(WARP_DIR, exist_ok=True)

        if not _port_open(SOCKS_PORT):
            wgcf = _fetch_tool("wgcf", arch)
            wireproxy = _fetch_tool("wireproxy", arch)
            profile = _ensure_profile(wgcf)
            _start_wireproxy(wireproxy, profile)
        else:
            _log("прокси уже запущен, использую его")

        try:
            _log("проверка: " + _check_warp())
        except Exception as e:
            _log(f"проверка WARP не прошла ({str(e)[:120]}), но прокси поднят — пробую")

        os.environ["YT_PROXY"] = f"socks5h://127.0.0.1:{SOCKS_PORT}"
        try:
            from cogs import music
            if _port_open(HTTP_PORT):
                _patch_ffmpeg(music)
            else:
                _log("HTTP-порт не открылся: звук с YouTube может не проигрываться")
        except Exception as e:
            _log(f"не удалось подключиться к music: {e}")
        _log("готово: YouTube теперь идёт через WARP")
    except Exception as e:
        _log(f"не получилось: {e}. Бот работает как раньше, запасной SoundCloud на месте")


def setup(bot):
    # в фоне: загрузка бинарников не должна задерживать запуск бота
    threading.Thread(target=_run, args=(bot,), name="yt_warp", daemon=True).start()
