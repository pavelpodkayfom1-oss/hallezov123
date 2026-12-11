"""Чинит запуск deno для yt-dlp на FadeHost.

FadeHost кладёт в окружение процессов свой хук (переменные FADEHOST_*, NODE_OPTIONS и т.п.),
который читает process.env.FADEHOST_DISCORD_API. yt-dlp запускает deno без прав на
окружение, поэтому deno падает с «NotCapable: Requires env access» и решатель JS-задач
YouTube не работает (нет подписей и ссылок на звук, отсюда «Requested format is not
available»). Ког заставляет yt-dlp запускать deno с чистым окружением.

Положи в cogs/yt_denofix.py и перезапусти бота.
"""
from __future__ import annotations

import os

_KEEP = ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "TEMP", "TMP", "USER",
         "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE", "DENO_DIR")


def _clean_env(original_env: dict) -> dict:
    env = {k: v for k, v in original_env.items()
           if k in _KEEP or k.upper() in ("HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY")}
    env.setdefault("PATH", os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"))
    return env


def _patch() -> None:
    try:
        from yt_dlp.extractor.youtube.jsc._builtin import deno as mod
    except Exception as e:
        print(f"🧼 yt_denofix: не удалось импортировать deno-провайдер yt-dlp: {e}", flush=True)
        return
    cls = mod.DenoJCP
    if getattr(cls, "_FIXED_ENV", False):
        return
    original = cls._get_env_options

    def _get_env_options(self):
        try:
            return _clean_env(original(self))
        except Exception:
            return _clean_env(dict(os.environ))

    cls._get_env_options = _get_env_options
    cls._FIXED_ENV = True
    print("🧼 yt_denofix: deno для yt-dlp теперь запускается с чистым окружением", flush=True)


def setup(bot):
    _patch()
