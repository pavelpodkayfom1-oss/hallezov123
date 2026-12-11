"""Ставит ночную сборку yt-dlp (один раз), если сейчас стоит стабильная.

Стабильный релиз yt-dlp выходит раз в несколько недель, а YouTube ломает извлечение чаще:
исправления сначала попадают в ночные сборки. Ког в фоне выполняет
`pip install -U --pre yt-dlp`, если установлена не dev-версия. Обычное обновление в main.py
ночную сборку не откатывает (pip не понижает версии).

После установки перезапусти бота один раз. Положи в cogs/yt_nightly.py.
Если с ночной сборкой станет хуже: pip install yt-dlp==2026.12.6 и удали этот файл.
"""
from __future__ import annotations

import importlib.metadata
import subprocess
import sys
import threading


def _log(text: str) -> None:
    print(f"🌙 yt_nightly: {text}", flush=True)


def _version() -> str:
    try:
        return importlib.metadata.version("yt-dlp")
    except importlib.metadata.PackageNotFoundError:
        return ""


def _run() -> None:
    try:
        before = _version()
        if "dev" in before:
            _log(f"уже ночная сборка {before}")
            return
        _log(f"стоит стабильная {before or '—'}, ставлю ночную сборку…")
        r = subprocess.run([sys.executable, "-m", "pip", "install", "-U", "--pre", "-q",
                            "--disable-pip-version-check", "yt-dlp"],
                           capture_output=True, text=True, timeout=300)
        if r.returncode != 0:
            _log(f"pip не справился: {(r.stderr or r.stdout).strip()[-200:]}")
            return
        after = _version()
        if after != before:
            _log(f"обновлено {before} → {after}. ПЕРЕЗАПУСТИ бота, чтобы новая версия заработала")
        else:
            _log(f"версия не изменилась ({after})")
    except Exception as e:
        _log(f"не получилось: {e}")


def setup(bot):
    threading.Thread(target=_run, name="yt_nightly", daemon=True).start()
