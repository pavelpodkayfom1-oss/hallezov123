"""Ставит JS-движок deno для yt-dlp: без него YouTube отдаёт пустой список форматов.

yt-dlp-ejs содержит только скрипты. Чтобы их выполнить, yt-dlp нужен внешний JS-движок
(по умолчанию deno). Без него даже с рабочими куки выходит
«Requested format is not available».

Этот ког при старте:
1. проверяет, есть ли deno в PATH;
2. если нет, ставит его через `pip install deno` (бесплатно, root не нужен);
3. добавляет папку с deno в PATH процесса, чтобы yt-dlp его нашёл.

Положи файл в cogs/yt_deno.py и перезапусти бота.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import sysconfig


def _find_deno() -> str:
    path = shutil.which("deno")
    if path:
        return path
    candidates = []
    try:
        candidates.append(sysconfig.get_path("scripts"))
    except Exception:
        pass
    candidates.append(os.path.join(os.path.dirname(sys.executable)))
    candidates.append(os.path.expanduser("~/.local/bin"))
    candidates.append(os.path.expanduser("~/.deno/bin"))
    names = ("deno.exe", "deno") if os.name == "nt" else ("deno",)
    for folder in candidates:
        for name in names:
            p = os.path.join(folder or "", name)
            if folder and os.path.isfile(p):
                return p
    try:
        import deno  # пакет с бинарником deno из PyPI

        return str(deno.find_deno_bin())
    except Exception:
        return ""


def _version(path: str) -> str:
    try:
        out = subprocess.run([path, "--version"], capture_output=True, text=True, timeout=20)
        return (out.stdout or "").splitlines()[0].strip()
    except Exception:
        return ""


def _ensure_deno() -> None:
    path = _find_deno()
    if not path:
        print("🟦 yt_deno: deno не найден, ставлю через pip…", flush=True)
        try:
            proc = subprocess.run(
                [sys.executable, "-m", "pip", "install", "-U", "--disable-pip-version-check",
                 "-q", "deno"],
                check=False, timeout=240,
            )
            if proc.returncode != 0:
                print(f"⚠️ yt_deno: pip вернул код {proc.returncode}", flush=True)
        except Exception as e:
            print(f"⚠️ yt_deno: не удалось поставить deno: {e}", flush=True)
        path = _find_deno()

    if not path:
        print("⚠️ yt_deno: deno так и не появился. YouTube может не отдавать форматы. "
              "Если на хостинге есть node, напиши мне.", flush=True)
        return

    folder = os.path.dirname(path)
    parts = os.environ.get("PATH", "").split(os.pathsep)
    if folder not in parts:
        os.environ["PATH"] = folder + os.pathsep + os.environ.get("PATH", "")
    ver = _version(path)
    print(f"🟦 yt_deno: deno готов ({ver or path})", flush=True)


def setup(bot):
    _ensure_deno()
