"""Авто-анонс стримов: семья узнаёт, что кто-то в эфире, без ручной кнопки.

Twitch API требует ключа и не влезает на хост, поэтому проверяем живой признак эфира
напрямую: превью-картинка `live_user_{канал}` отдаётся только пока стрим идёт.
Офлайн Twitch не отвечает 404 — он отдаёт 302 на заглушку `ttv-static/404_preview`.
Поэтому редирект не разворачиваем: 302 на заглушку = офлайн, 200 = эфир.
Один HEAD-запрос на канал раз в ~90 секунд, ни ключей, ни лишней памяти.

Бот следит за переходом «офлайн → онлайн»: тогда карточка в стиле медиа-панели
(баннер, название стрима, категория, зрители) и пинг роли. Обратный переход пишет
одну короткую строку, чтобы «ушёл» тоже было видно.

Каналы попадают сюда сами: после анонса Twitch через `/media` или `/media_send`
бот подписывается на канал и дальше оповещает уже без кнопок.
"""
import json
import os
import time
from typing import Dict, Optional

import disnake
from disnake.ext import commands, tasks

from utils import brand
from utils.checks import get_text, is_admin, load_config
from utils.embeds import card, clip, list_embed, note_embed

STATE_FILE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                          "streams.json")
PREVIEW = "https://static-cdn.jtvnw.net/previews-ttv/live_user_{login}-1280x720.jpg"
CHECK_SECONDS = 90
MAX_CHANNELS = 20
# Заглушка Twitch ровно такого размера; живой кадр всегда тяжелее.
PLACEHOLDER_BYTES = 20044


def _status_is_live(status: int, location: str = "", length: str = "") -> Optional[bool]:
    """Ответ превью → True (эфир), False (офлайн) или None (непонятно).

    Офлайн Twitch отдаёт 302 на `static-cdn.jtvnw.net/ttv-static/404_preview-*.jpg`.
    Если редирект всё-таки развернули, признак тот же — размер заглушки 20044 байта.
    """
    where = str(location or "").lower()
    if status in (301, 302, 303, 307, 308):
        if "404_preview" in where or "ttv-static" in where:
            return False
        return None
    if status == 200:
        try:
            size = int(length) if length else 0
        except (TypeError, ValueError):
            size = 0
        return False if size == PLACEHOLDER_BYTES else True
    if status == 404:
        return False
    return None


def _load() -> dict:
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        data = {}
    if not isinstance(data, dict):
        data = {}
    data.setdefault("subs", {})
    data.setdefault("channel", 0)
    return data


def _save(data: dict) -> None:
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, STATE_FILE)


def _login(raw: str) -> str:
    """`https://twitch.tv/PodKayfom` → `podkayfom`."""
    text = str(raw or "").strip().lower()
    for cut in ("twitch.tv/", "/"):
        if cut in text:
            text = text.rsplit(cut, 1)[-1]
    return "".join(c for c in text if c.isalnum() or c in "_")[:40]


def add_subscription(login: str, label: str = "", role: int = 0,
                     live_now: bool = False) -> str:
    """Подписывает канал на автооповещение. Возвращает итог для текста ответа.

    `live_now` — стрим уже идёт (человек только что анонсировал его вручную):
    тогда бот запоминает «уже в эфире» и не присылает второй анонс через минуту.
    """
    slug = _login(login)
    if len(slug) < 2:
        return "bad"
    data = _load()
    subs = data.setdefault("subs", {})
    if slug in subs:
        return "exists"
    if len(subs) >= MAX_CHANNELS:
        return "full"
    subs[slug] = {"label": clip(label or slug, 40), "role": int(role or 0),
                  "live": bool(live_now), "since": int(time.time()) if live_now else 0,
                  "added": int(time.time()), "auto": True}
    _save(data)
    return "added"


_NO_CHANNEL = {"at": 0.0}


def _warn_no_channel() -> None:
    """Про «некуда анонсировать» пишем раз в час, а не каждые 90 секунд."""
    now = time.time()
    if now - _NO_CHANNEL["at"] < 3600:
        return
    _NO_CHANNEL["at"] = now
    print("[streams] канал анонсов не выбран: /стримы → «Куда анонсировать» "
          "или /media_channel", flush=True)


class StreamModal(disnake.ui.Modal):
    def __init__(self):
        super().__init__(
            title="Следить за стримом",
            custom_id="hzstream:add",
            components=[
                disnake.ui.TextInput(label="Канал (twitch.tv/имя)", custom_id="login",
                                     style=disnake.TextInputStyle.short,
                                     placeholder="twitch.tv/podkayfom", max_length=60),
                disnake.ui.TextInput(label="Как показывать (можно пустой)", custom_id="label",
                                     style=disnake.TextInputStyle.short,
                                     placeholder="Фом — Main", max_length=40, required=False),
                disnake.ui.TextInput(label="Роль для пинга (<@&123> или ID, можно пустой)",
                                     custom_id="role", style=disnake.TextInputStyle.short,
                                     placeholder="<@&1529412321456164904>", max_length=30,
                                     required=False),
            ])

    async def callback(self, inter: disnake.ModalInteraction):
        cog: "Streams" = inter.bot.get_cog("Streams")
        await cog.add(inter, inter.text_values["login"].strip(),
                      inter.text_values.get("label", "").strip(),
                      inter.text_values.get("role", "").strip())


class StreamPickView(disnake.ui.View):
    """Одноразовый селект «какой канал перестать следить»."""

    def __init__(self, subs: Dict[str, dict]):
        super().__init__(timeout=600)
        for slug, sub in list(subs.items())[:25]:
            self.del_pick.add_option(label=clip(sub.get("label", slug), 90), value=slug)

    @disnake.ui.select(custom_id="hzstream:del_pick", placeholder="Какой канал убрать?",
                       max_values=1)
    async def del_pick(self, select: disnake.ui.Select, inter: disnake.MessageInteraction):
        if not is_admin(inter.author):
            return
        data = _load()
        removed = (data.get("subs") or {}).pop(select.values[0], None)
        _save(data)
        await inter.response.edit_message(
            embed=note_embed(f"🗑 Перестал следить: {removed.get('label') or select.values[0]}"
                             if removed else "Такого канала уже нет."), view=None)


class StreamsView(disnake.ui.View):
    """Постоянная панель: кнопки должны работать и после рестарта бота."""

    def __init__(self):
        super().__init__(timeout=None)

    @disnake.ui.button(label="Добавить канал", emoji="➕", style=disnake.ButtonStyle.success,
                       custom_id="hzstream:add_btn", row=0)
    async def add_btn(self, button, inter: disnake.MessageInteraction):
        if not is_admin(inter.author):
            return await inter.response.send_message(
                embed=note_embed("❌ Каналы добавляет руководство семьи."), ephemeral=True)
        await inter.response.send_modal(StreamModal())

    @disnake.ui.button(label="Убрать канал", emoji="🗑", style=disnake.ButtonStyle.danger,
                       custom_id="hzstream:del", row=0)
    async def del_btn(self, button, inter: disnake.MessageInteraction):
        if not is_admin(inter.author):
            return await inter.response.send_message(
                embed=note_embed("❌ Каналы убирает руководство семьи."), ephemeral=True)
        subs = _load().get("subs") or {}
        if not subs:
            return await inter.response.send_message(
                embed=note_embed("Следить пока не за чем — сначала добавь канал."), ephemeral=True)
        await inter.response.send_message(embed=note_embed("Выбери канал."),
                                          view=StreamPickView(subs), ephemeral=True)

    @disnake.ui.button(label="Обновить", emoji="🔄", style=disnake.ButtonStyle.secondary,
                       custom_id="hzstream:refresh", row=0)
    async def refresh(self, button, inter: disnake.MessageInteraction):
        await inter.response.edit_message(embed=await _panel(inter.bot, inter.guild),
                                          view=StreamsView())

    @disnake.ui.channel_select(placeholder="📣 Куда анонсировать", custom_id="hzstream:chan",
                               channel_types=[disnake.ChannelType.text], row=1)
    async def pick_channel(self, select: disnake.ui.ChannelSelect, inter: disnake.MessageInteraction):
        if not is_admin(inter.author):
            return await inter.response.send_message(
                embed=note_embed("❌ Канал анонсов выбирает руководство семьи."), ephemeral=True)
        data = _load()
        data["channel"] = select.values[0].id
        _save(data)
        await inter.response.send_message(
            embed=note_embed(f"📣 Анонсы пойдут в {select.values[0].mention}."), ephemeral=True)


def _media_channel_id() -> int:
    return int((load_config().get("channels") or {}).get("media_channel_id") or 0)


async def _panel(bot, guild: Optional[disnake.Guild]) -> disnake.Embed:
    data = _load()
    subs = data.get("subs") or {}
    live = brand.emoji(bot, "hz_megaphone", "🔴")
    rows = []
    for slug, sub in sorted(subs.items(), key=lambda kv: (not kv[1].get("live"),
                                                           kv[1].get("label", ""))):
        mark = f"{live} в эфире" if sub.get("live") else "⚫ офлайн"
        since = ""
        if sub.get("live") and sub.get("since"):
            since = f" · с {time.strftime('%H:%M', time.localtime(sub['since']))}"
        rows.append([clip(sub.get("label") or slug, 60),
                     f"[{slug}](https://twitch.tv/{slug}) · {mark}{since}" +
                     (f"\nпинг <@&{sub['role']}>" if sub.get("role") else "")])
    ch_id = int(data.get("channel") or 0) or _media_channel_id()
    if ch_id:
        where = f"<#{ch_id}>" + ("" if data.get("channel") else " (канал медиа)")
    else:
        where = "не выбран — выбери селектом ниже"
    embed = list_embed("📡 Стримы под наблюдением", rows, guild=guild, inline=False,
                       empty=f"Каналов нет. Добавь до {MAX_CHANNELS} кнопкой «➕ Добавить канал» "
                             "или просто анонсируй стрим через `/media` — бот подпишется сам.",
                       note=f"Проверка каждые {CHECK_SECONDS} сек · бот оповещает сам, "
                            f"кнопки не нужны · анонсы в {where}")
    if not ch_id:
        embed.color = disnake.Color(0xF39C12)
    return embed


class Streams(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    def cog_unload(self):
        self.watch.stop()

    @commands.Cog.listener()
    async def on_ready(self):
        if not getattr(self.bot, "_streams_view_added", False):
            self.bot.add_view(StreamsView())
            self.bot._streams_view_added = True
        if not self.watch.is_running():
            self.watch.change_interval(seconds=CHECK_SECONDS)
            self.watch.start()

    @commands.slash_command(name="стримы", description="Панель авто-анонсов Twitch-стримов",
                            contexts=disnake.InteractionContextTypes(guild=True))
    @commands.check(is_admin)
    async def streams_panel(self, inter: disnake.ApplicationCommandInteraction):
        await inter.channel.send(embed=await _panel(inter.bot, inter.guild), view=StreamsView())
        await inter.response.send_message(embed=note_embed("✅ Панель стримов отправлена."),
                                          ephemeral=True)

    async def add(self, inter, raw_login: str, label: str, raw_role: str) -> None:
        slug = _login(raw_login)
        if len(slug) < 2:
            return await inter.response.send_message(
                embed=note_embed("❌ Не понял имя канала. Формат: `twitch.tv/имя`."),
                ephemeral=True)
        data = _load()
        subs = data.setdefault("subs", {})
        if len(subs) >= MAX_CHANNELS and slug not in subs:
            return await inter.response.send_message(
                embed=note_embed(f"❌ Максимум {MAX_CHANNELS} каналов — убери лишние."),
                ephemeral=True)
        role = "".join(c for c in str(raw_role or "") if c.isdigit())
        if role:
            if inter.guild.get_role(int(role)) is None:
                return await inter.response.send_message(
                    embed=note_embed("❌ Такой роли на сервере нет."), ephemeral=True)
        subs[slug] = {"label": clip(label or slug, 40), "role": int(role) if role else 0,
                      "live": subs.get(slug, {}).get("live", False),
                      "since": subs.get(slug, {}).get("since", 0),
                      "added": int(time.time())}
        _save(data)
        await inter.response.send_message(
            embed=note_embed(f"📡 Слежу за [twitch.tv/{slug}](https://twitch.tv/{slug}). "
                             "Первый анон — как только увижу эфир."), ephemeral=True)

    @tasks.loop(seconds=CHECK_SECONDS)
    async def watch(self):
        data = _load()
        subs = data.get("subs") or {}
        if not subs:
            return
        session = getattr(self.bot.http, "session", None)
        if session is None:
            return
        for slug, sub in list(subs.items()):
            live = await self._is_live(session, slug)
            if live is None:
                continue  # сеть/ошибка — не трогаем состояние
            if live and not sub.get("live"):
                sub["live"] = True
                sub["since"] = int(time.time())
                _save(data)
                await self._announce(slug, sub)
            elif not live and sub.get("live"):
                sub["live"] = False
                sub["since"] = 0
                _save(data)
                await self._went_offline(slug, sub)

    @watch.error
    async def watch_error(self, error):
        print(f"[streams] цикл проверки: {error}")

    async def _is_live(self, session, slug: str) -> Optional[bool]:
        """True — эфир, False — офлайн, None — сеть не ответила или ответ странный.

        HEAD не качает кадр; редирект не разворачиваем, иначе офлайн придёт как
        200 с заглушкой вместо 302. Если CDN не понял HEAD — короткий GET без чтения.
        """
        url = PREVIEW.format(login=slug)
        try:
            async with session.head(url, allow_redirects=False) as resp:
                answer = _status_is_live(resp.status, resp.headers.get("Location"),
                                         resp.headers.get("Content-Length"))
                if answer is not None:
                    return answer
            async with session.get(url, allow_redirects=False) as resp:
                answer = _status_is_live(resp.status, resp.headers.get("Location"),
                                         resp.headers.get("Content-Length"))
                resp.close()
                return answer
        except Exception:
            return None

    async def _target(self, data: dict):
        ch_id = int(data.get("channel") or 0) or _media_channel_id()
        if not ch_id:
            return None
        try:
            return self.bot.get_channel(ch_id) or await self.bot.fetch_channel(ch_id)
        except disnake.HTTPException:
            return None

    async def _announce(self, slug: str, sub: dict) -> None:
        """Карточка как в медиа-панели: баннер, название, категория, зрители."""
        data = _load()
        channel = await self._target(data)
        if channel is None:
            _warn_no_channel()
            return
        media = None
        info: dict = {}
        try:
            from cogs import media as media_mod
            media = media_mod
            info = await media_mod.gather_stream(f"https://twitch.tv/{slug}") or {}
        except Exception as error:
            print(f"[streams] данные стрима {slug}: {type(error).__name__}: {error}", flush=True)
            media = None

        name = clip(sub.get("label") or slug, 40)
        link = f"https://twitch.tv/{slug}"
        when = time.strftime("%H:%M", time.localtime(sub.get("since") or time.time()))
        title = str(info.get("title") or "").strip()
        game = str(info.get("game") or "").strip()
        viewers = info.get("viewers")

        embed = card(f"🔴 {name} — в эфире", guild=channel.guild, color_key="embed_color")
        lines = []
        if sub.get("role"):
            ping = role_ping(self.bot, sub["role"])
            if ping:
                lines.append(ping)
        lines.append(f"[**twitch.tv/{slug}**]({link}) начал стрим в {when}.")
        if title and title.lower() not in (name.lower(), slug):
            lines.append(f"«{clip(title, 200)}»")
        embed.description = "\n".join(lines)

        if game:
            embed.add_field(name="🎮 Категория", value=clip(game, 100), inline=True)
        if viewers:
            embed.add_field(name="👀 Зрителей", value=f"{int(viewers):,}".replace(",", " "),
                            inline=True)

        file = None
        if media is not None:
            try:
                file = media.put_banner(embed)
            except Exception:
                file = None
        has_banner = bool(file) or bool(getattr(embed.image, "url", None))
        # Живой кадр стрима: если баннер уже занял большую картинку — кладём миниатюрой.
        preview = PREVIEW.format(login=slug)
        if has_banner:
            embed.set_thumbnail(url=preview)
        else:
            embed.set_image(url=preview)

        view = disnake.ui.View(timeout=None)
        view.add_item(disnake.ui.Button(label="Смотреть на Twitch", emoji="▶",
                                        style=disnake.ButtonStyle.link, url=link))
        try:
            await channel.send(embed=embed, view=view, file=file)
        except disnake.HTTPException:
            pass

    async def _went_offline(self, slug: str, sub: dict) -> None:
        elapsed = time.time() - (sub.get("since") or time.time())
        if elapsed > 24 * 3600:
            return  # запись залежалась (например, с прошлой версии) — молча сбрасываем
        data = _load()
        channel = await self._target(data)
        if channel is None:
            return
        name = clip(sub.get("label") or slug, 40)
        minutes = max(1, int(elapsed / 60))
        try:
            await channel.send(embed=note_embed(f"⚫ {name} завершил стрим · в эфире был {minutes} мин"))
        except disnake.HTTPException:
            pass


def role_ping(bot, role_id: int) -> str:
    role = bot.get_role(int(role_id)) if role_id else None
    return role.mention if role else ""


def setup(bot: commands.Bot):
    bot.add_cog(Streams(bot))
