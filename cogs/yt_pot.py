"""PO-токены для YouTube (без root, бесплатно).

YouTube всё чаще не отдаёт форматы («Requested format is not available»), если клиент не
прислал «токен человека» (PO token). Этот ког сам:

1. ставит через pip node (пакет nodejs-wheel-binaries) и плагин yt-dlp
   bgutil-ytdlp-pot-provider (плагин сам находит локальный сервер на порту 4416);
2. один раз скачивает исходники сервера токенов с GitHub, ставит зависимости (npm)
   и компилирует (tsc), всё в папке .pot рядом с main.py;
3. запускает сервер токенов в фоне на 127.0.0.1:4416.

Первый запуск занимает 1-3 минуты и ~300 МБ памяти на время сборки. Если плагин
только что поставился, перезапусти бота ещё раз: yt-dlp подхватывает плагины при старте.

Это НЕ меняет IP. Если YouTube банит сам адрес хостинга, токены не помогут.
Положи файл в cogs/yt_pot.py. Папку .pot в git не добавляй.
"""
from __future__ import annotations

import atexit
import importlib.metadata
import io
import json
import os
import socket
import subprocess
import sys
import tarfile
import threading
import time
import urllib.request

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
POT_DIR = os.path.join(BASE_DIR, ".pot")
PORT = 4416
DEFAULT_TAG = "2.0.2"
PIP_PACKAGES = ["nodejs-wheel-binaries", "bgutil-ytdlp-pot-provider"]

_proc = None


def _log(text: str) -> None:
    print(f"🔑 yt_pot: {text}", flush=True)


def _port_open() -> bool:
    try:
        with socket.create_connection(("127.0.0.1", PORT), timeout=1.5):
            return True
    except OSError:
        return False


def _tail(path: str, n: int = 400) -> str:
    try:
        with open(path, "rb") as f:
            return f.read()[-n:].decode("utf-8", "replace").strip()
    except Exception:
        return ""


def _have(module: str) -> bool:
    try:
        __import__(module)
        return True
    except Exception:
        return False


def _ensure_pip() -> bool:
    """True, если плагин уже был установлен до этого запуска (его можно использовать сейчас)."""
    plugin_ready = True
    try:
        importlib.metadata.version("bgutil-ytdlp-pot-provider")
    except importlib.metadata.PackageNotFoundError:
        plugin_ready = False
    if plugin_ready and _have("nodejs_wheel"):
        return True
    _log("ставлю пакеты через pip…")
    r = subprocess.run([sys.executable, "-m", "pip", "install", "-q", *PIP_PACKAGES],
                       capture_output=True, text=True, timeout=300)
    if r.returncode != 0:
        raise RuntimeError(f"pip: {(r.stderr or r.stdout).strip()[-300:]}")
    return plugin_ready


def _plugin_tag() -> str:
    try:
        return importlib.metadata.version("bgutil-ytdlp-pot-provider")
    except Exception:
        return DEFAULT_TAG


def _node_paths():
    import nodejs_wheel
    root = os.path.join(os.path.dirname(os.path.abspath(nodejs_wheel.__file__)))
    node = os.path.join(root, "bin", "node")
    return node


def _run_cmd(cmd: list, cwd: str, timeout: int, what: str) -> None:
    r = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout)
    if r.returncode != 0:
        raise RuntimeError(f"{what}: {(r.stderr or r.stdout).strip()[-300:]}")


def _http_get(url: str, timeout: int = 120) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (yt_pot)"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def _build_server(node: str) -> str:
    """Скачивает и собирает сервер токенов. Возвращает путь к build/main.js."""
    server_dir = os.path.join(POT_DIR, "server")
    main_js = os.path.join(server_dir, "build", "main.js")
    if os.path.isfile(main_js):
        return main_js
    os.makedirs(POT_DIR, exist_ok=True)

    tag = _plugin_tag()
    _log(f"скачиваю сервер токенов {tag}…")
    url = f"https://codeload.github.com/Brainicism/bgutil-ytdlp-pot-provider/tar.gz/refs/tags/{tag}"
    data = _http_get(url)
    tmp = os.path.join(POT_DIR, "src_tmp")
    os.makedirs(tmp, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
        tar.extractall(tmp)
    top = os.listdir(tmp)[0]
    src_server = os.path.join(tmp, top, "server")
    if os.path.isdir(server_dir):
        import shutil
        shutil.rmtree(server_dir, ignore_errors=True)
    os.replace(src_server, server_dir)
    import shutil
    shutil.rmtree(tmp, ignore_errors=True)

    _log("ставлю зависимости (npm), это 1-2 минуты…")
    npm_code = "import sys,nodejs_wheel.executable as e; sys.exit(e.npm(sys.argv[1:]))"
    _run_cmd([sys.executable, "-c", npm_code, "ci", "--no-audit", "--no-fund"],
             server_dir, 600, "npm ci")
    _log("компилирую сервер (tsc)…")
    _run_cmd([node, os.path.join("node_modules", "typescript", "bin", "tsc")],
             server_dir, 300, "tsc")
    if not os.path.isfile(main_js):
        raise RuntimeError("после сборки нет build/main.js")
    return main_js


def _start_server(node: str, main_js: str) -> None:
    global _proc
    log_path = os.path.join(POT_DIR, "server.log")
    log = open(log_path, "ab")
    _proc = subprocess.Popen([node, main_js, "--port", str(PORT)],
                             cwd=os.path.dirname(os.path.dirname(main_js)),
                             stdout=log, stderr=log, stdin=subprocess.DEVNULL)
    atexit.register(_stop)
    for _ in range(60):
        if _port_open():
            return
        if _proc.poll() is not None:
            raise RuntimeError(f"сервер сразу завершился (код {_proc.returncode}): {_tail(log_path)}")
        time.sleep(0.5)
    raise RuntimeError(f"сервер не открыл порт за 30 секунд: {_tail(log_path)}")


def _stop() -> None:
    try:
        if _proc and _proc.poll() is None:
            _proc.terminate()
    except Exception:
        pass


def _probe() -> str:
    """Просим сервер выдать токен: так видно, достаёт ли он YouTube с этого IP."""
    req = urllib.request.Request(
        f"http://127.0.0.1:{PORT}/get_pot",
        data=json.dumps({"content_binding": "yt_pot_probe"}).encode(),
        headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            body = json.loads(r.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        return f"сервер ответил {e.code}: {e.read().decode('utf-8', 'replace')[:200]}"
    token = body.get("poToken") or ""
    return f"токен получен ({len(token)} символов)" if token else f"ответ без токена: {str(body)[:200]}"


def _run(bot) -> None:
    try:
        if not sys.platform.startswith("linux"):
            _log("рассчитан на Linux-хостинг, на этой системе пропускаю")
            return
        plugin_ready = _ensure_pip()
        node = _node_paths()
        if not _port_open():
            main_js = _build_server(node)
            _start_server(node, main_js)
        else:
            _log("сервер токенов уже запущен, использую его")
        try:
            _log("проверка: " + _probe())
        except Exception as e:
            _log(f"проверка не прошла ({str(e)[:150]})")
        if plugin_ready:
            _log("готово: плагин на месте, yt-dlp будет брать токены с локального сервера")
        else:
            _log("плагин только что установлен: ПЕРЕЗАПУСТИ бота ещё раз, тогда yt-dlp его подхватит")
    except Exception as e:
        _log(f"не получилось: {e}. Бот работает как раньше")


def setup(bot):
    # в фоне: сборка не должна задерживать запуск бота
    threading.Thread(target=_run, args=(bot,), name="yt_pot", daemon=True).start()
