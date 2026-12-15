"""Бесплатный прокси для YouTube через Cloudflare WARP (warp-plus, без root).

Зачем: YouTube помечает IP хостинга как робота, и музыка не играет. WARP даёт
другой адрес, обычно не помеченный.

Как устроено (всё в пользовательском режиме, root не нужен):
1. С GitHub скачивается один бинарник `warp-plus` (WireGuard внутри процесса,
   без /dev/net/tun — прошлый wireproxy падал именно на нём).
2. Бинарник регистрирует бесплатный WARP-ключ и поднимает SOCKS5 на 127.0.0.1:40000.
3. Рядом поднимается маленький HTTP-мост 127.0.0.1:40001 → SOCKS5: ffmpeg не
   умеет SOCKS, а HTTP-прокси умеет, и через него идут уже и звук, и обложки.
4. YT_PROXY=http://127.0.0.1:40001 — music.py читает его сам, отдельно ничего
   прописывать не надо.

Если WARP не поднялся, бот работает как раньше: просто без прокси.
"""
from __future__ import annotations

import atexit
import os
import platform
import select
import shutil
import socket
import subprocess
import threading
import time
import urllib.request
import zipfile
from urllib.parse import urlparse

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WARP_DIR = os.path.join(BASE_DIR, ".warp")
SOCKS_PORT = 40000
HTTP_PORT = 40001
VERSION = "v1.2.6"
DELAY = 20
UA = "Mozilla/5.0 (X11; Linux x86_64)"


def _log(text: str) -> None:
    print(f"\U0001F310 yt_warp: {text}", flush=True)


def _asset_name() -> str:
    machine = (platform.machine() or "").lower()
    system = (platform.system() or "").lower()
    if system == "windows":
        plat = "windows-amd64" if machine in ("amd64", "x86_64") else "windows-arm64"
    else:
        plat = {"aarch64": "linux-arm64", "armv7l": "linux-arm7"}.get(machine,
                                                                     "linux-amd64")
    return f"warp-plus_{plat}"


def _ensure_binary() -> str:
    """Скачивает warp-plus при первом запуске (в git не кладём — 20 МБ)."""
    path = os.path.join(WARP_DIR, "warp-plus")
    if os.path.exists(path) and os.path.getsize(path) > 1_000_000:
        return path
    os.makedirs(WARP_DIR, exist_ok=True)
    asset = _asset_name()
    url = (f"https://github.com/bepass-org/warp-plus/releases/download/"
           f"{VERSION}/{asset}.zip")
    _log(f"скачиваю {asset}…")
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=120) as r:
        data = r.read()
    tmp = os.path.join(WARP_DIR, "wp.zip")
    with open(tmp, "wb") as f:
        f.write(data)
    with zipfile.ZipFile(tmp) as z:
        member = next(n for n in z.namelist() if n.endswith(("warp-plus",
                                                             "warp-plus.exe")))
        with z.open(member) as src, open(path, "wb") as dst:
            shutil.copyfileobj(src, dst)
    os.chmod(path, 0o755)
    try:
        os.unlink(tmp)
    except OSError:
        pass
    _log(f"бинарник готов: {os.path.getsize(path) // 1024} КБ")
    return path


# ---------- маленький HTTP-прокси поверх SOCKS5 ----------

def _recv_exact(sock: socket.socket, n: int) -> bytes:
    buf = b""
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise OSError("socks: поток закрыт")
        buf += chunk
    return buf


def _socks5_connect(host: str, port: int, timeout: float = 20) -> socket.socket:
    sock = socket.create_connection(("127.0.0.1", SOCKS_PORT), timeout=timeout)
    sock.sendall(b"\x05\x01\x00")
    if _recv_exact(sock, 2) != b"\x05\x00":
        raise OSError("socks: метод не принят")
    name = host.encode("idna")
    sock.sendall(b"\x05\x01\x00\x03" + bytes([len(name)]) + name
                 + port.to_bytes(2, "big"))
    head = _recv_exact(sock, 4)
    if head[1] != 0:
        raise OSError(f"socks: отказ {head[1]}")
    atyp = head[3]
    if atyp == 1:
        _recv_exact(sock, 6)
    elif atyp == 4:
        _recv_exact(sock, 18)
    else:
        _recv_exact(sock, _recv_exact(sock, 1)[0] + 2)
    return sock


def _pipe(client: socket.socket, upstream: socket.socket) -> None:
    socks = [client, upstream]
    while True:
        ready, _, _ = select.select(socks, [], [], 60)
        if not ready:
            continue
        for src in ready:
            data = src.recv(65536)
            if not data:
                return
            (upstream if src is client else client).sendall(data)


def _serve_one(client: socket.socket) -> None:
    try:
        client.settimeout(20)
        buf = b""
        while b"\r\n\r\n" not in buf and len(buf) < 65536:
            chunk = client.recv(4096)
            if not chunk:
                return
            buf += chunk
        head, _, rest = buf.partition(b"\r\n\r\n")
        first = head.split(b"\r\n")[0].decode("latin-1")
        parts = first.split()
        if len(parts) < 2:
            return
        method, target = parts[0], parts[1]
        if method.upper() == "CONNECT":
            host, _, port = target.rpartition(":")
            upstream = _socks5_connect(host.strip("[]"), int(port or 443))
            client.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
            if rest:
                upstream.sendall(rest)
        else:  # обычный http:// через абсолютный адрес
            u = urlparse(target)
            if not u.hostname:
                return
            upstream = _socks5_connect(u.hostname, u.port or 80)
            path = (u.path or "/") + (("?" + u.query) if u.query else "")
            lines = [f"{method} {path} HTTP/1.1"]
            lines += [h.decode("latin-1") for h in head.split(b"\r\n")[1:]]
            upstream.sendall(("\r\n".join(lines) + "\r\n\r\n").encode("latin-1") + rest)
        client.settimeout(None)
        _pipe(client, upstream)
    except Exception:
        pass
    finally:
        for s in (client,):
            try:
                s.close()
            except OSError:
                pass


def _start_http_bridge() -> None:
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", HTTP_PORT))
    srv.listen(64)

    def loop():
        while True:
            try:
                conn, _ = srv.accept()
            except OSError:
                return
            threading.Thread(target=_serve_one, args=(conn,), daemon=True).start()

    threading.Thread(target=loop, name="warp_http", daemon=True).start()
    _log(f"HTTP-мост готов: 127.0.0.1:{HTTP_PORT}")


# ---------- сам WARP ----------

_PROC = None
_LOCK = threading.Lock()


def _stop() -> None:
    global _PROC
    with _LOCK:
        proc, _PROC = _PROC, None
    if proc and proc.poll() is None:
        try:
            proc.kill()
        except OSError:
            pass


atexit.register(_stop)


def _spawn(binary: str, extra: list) -> subprocess.Popen:
    args = [binary, "-b", f"127.0.0.1:{SOCKS_PORT}", "--cache-dir",
            os.path.join(WARP_DIR, "cache")] + extra
    env = dict(os.environ)
    env.pop("HTTP_PROXY", None)
    env.pop("HTTPS_PROXY", None)
    proc = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            env=env, text=True, errors="replace", bufsize=1)

    def pump():
        for line in proc.stdout:
            line = line.strip()
            if line:
                _log("  " + line[:200])

    threading.Thread(target=pump, daemon=True).start()
    return proc


def _youtube_works() -> bool:
    """Проверка через сам yt-dlp: прокси реально пускает в YouTube."""
    try:
        import yt_dlp

        opts = {"proxy": f"socks5h://127.0.0.1:{SOCKS_PORT}", "skip_download": True,
                "quiet": True, "no_warnings": True, "socket_timeout": 15,
                "cachedir": False, "format": "bestaudio/best", "noplaylist": True,
                "retries": 0}
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info("https://www.youtube.com/watch?v=dQw4w9WgXcQ",
                                    download=False)
        return bool((info or {}).get("formats"))
    except Exception as e:
        _log(f"проверка YouTube через WARP не прошла: {type(e).__name__}: {str(e)[:90]}")
        return False


def _try_mode(binary: str, extra: list, tag: str, wait: int = 45) -> bool:
    global _PROC
    _stop()
    _log(f"запуск WARP ({tag})…")
    proc = _spawn(binary, extra)
    with _LOCK:
        _PROC = proc
    deadline = time.time() + wait
    while time.time() < deadline:
        if proc.poll() is not None:
            _log(f"{tag}: процесс завершился (код {proc.returncode})")
            return False
        try:
            socket.create_connection(("127.0.0.1", SOCKS_PORT), timeout=1).close()
            break
        except OSError:
            time.sleep(1)
    else:
        _log(f"{tag}: порт {SOCKS_PORT} так и не открылся")
        return False
    if _youtube_works():
        return True
    _log(f"{tag}: туннель есть, но YouTube через него не отвечает")
    return False


def _run() -> None:
    time.sleep(DELAY)
    if (os.getenv("YT_PROXY") or "").strip():
        _log("YT_PROXY уже задан — WARP не нужен")
        return
    try:
        binary = _ensure_binary()
    except Exception as e:
        _log(f"бинарник не скачался: {type(e).__name__}: {str(e)[:120]}. "
             "Бот работает как раньше")
        return
    attempts = [
        (["-4"], "обычный"),
        (["-4", "--gool"], "warp-в-warp"),
        (["-4", "--scan"], "подбор адреса"),
    ]
    for extra, tag in attempts:
        if _try_mode(binary, extra, tag):
            _start_http_bridge()
            os.environ["YT_PROXY"] = f"http://127.0.0.1:{HTTP_PORT}"
            _log(f"готово: YouTube идёт через WARP ({tag}), "
                 f"YT_PROXY=http://127.0.0.1:{HTTP_PORT}")
            _watch(binary, extra)
            return
    _stop()
    _log("WARP не поднялся: бот работает как раньше, без прокси")


def _watch(binary: str, extra: list) -> None:
    """Следит, чтобы туннель не умер молча."""
    restarts = 0
    while True:
        time.sleep(120)
        proc = _PROC
        if proc is not None and proc.poll() is None:
            continue
        if restarts >= 3:
            _log("WARP падал 3 раза — выключаю прокси")
            os.environ.pop("YT_PROXY", None)
            return
        restarts += 1
        _log(f"WARP упал, перезапуск #{restarts}")
        if _try_mode(binary, extra, "перезапуск", wait=30):
            os.environ["YT_PROXY"] = f"http://127.0.0.1:{HTTP_PORT}"
        else:
            os.environ.pop("YT_PROXY", None)


def setup(bot) -> None:
    # Проверено на этом хостинге: WireGuard не поднимается вообще (Wireproxy и
    # warp-plus падают на одном и том же «Unable to update bind»), поэтому по
    # умолчанию WARP выключен и не тратит время при старте. Включить, если
    # хостинг сменится: YT_WARP=1 в переменных.
    if not (os.getenv("YT_WARP") or "").strip():
        return
    try:
        threading.Thread(target=_run, name="yt_warp", daemon=True).start()
    except Exception as e:
        _log(f"не запустилось: {type(e).__name__}: {e}")
