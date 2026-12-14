"""Жалобы-тикеты: кнопка в канале → отдельный приватный канал на каждое обращение.

Своя ветка (категория «ОБРАЩЕНИЯ») и два канала:
  • `подать-обращение` — витрина с кнопкой, писать в неё нельзя, только нажать;
  • `логи-обращений`   — итоги закрытых обращений, видят только модерация и админы.

Каждое обращение — свой канал `жалоба-0001` внутри ветки: автор видит только его,
модерация — все. Внутри карточка (на кого, что случилось, когда, скрины) и кнопки
«Взять в работу» / «Закрыть». После закрытия автор продолжает видеть канал и итог,
но писать больше не может; итог уходит в логи и в ЛС автору.

Состояние живёт в tickets.json ПО СЕРВЕРАМ: у каждого сервера своя ветка, своя роль
модерации и свой журнал.
"""
import json
import os
import time
from typing import List, Optional

import disnake
from disnake.ext import commands

from utils import brand, guild_cfg
from utils.checks import is_admin, load_config
from utils.embeds import card, clip, note_embed, panel_embed

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STATE_FILE = os.path.join(BASE_DIR, "tickets.json")

CATEGORY = "ОБРАЩЕНИЯ"
CHANNELS = {"panel": "подать-обращение", "log": "логи-обращений"}
COLOR = "cmp_color"

MAX_TICKETS = 200
MAX_OPEN_PER_USER = 3
MAX_PHOTOS = 3
MAX_PHOTO_MB = 8

BTN_OPEN = "Подать жалобу"


# ─────────────────────────── состояние ───────────────────────────

def _all() -> dict:
    if not os.path.exists(STATE_FILE):
        return {"guilds": {}}
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return {"guilds": {}}
    if not isinstance(data.get("guilds"), dict):
        data["guilds"] = {}
    return data


def _save(data: dict) -> None:
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except OSError as error:
        print(f"⚠️ tickets.json не сохранён: {error}", flush=True)


def _key(gid) -> str:
    return str(int(gid or 0))


def _srv(gid) -> dict:
    data = _all()
    st = data["guilds"].get(_key(gid)) or {}
    st.setdefault("channels", {})
    st.setdefault("roles", [])
    st.setdefault("seq", 0)
    st.setdefault("tickets", {})
    return st


def _put(gid, st: dict) -> None:
    data = _all()
    data["guilds"][_key(gid)] = st
    _save(data)


def _chan(st: dict, key: str) -> int:
    try:
        return int((st.get("channels") or {}).get(key) or 0)
    except (TypeError, ValueError):
        return 0


def _roles(st: dict) -> List[int]:
    return [int(r) for r in (st.get("roles") or []) if str(r).isdigit()]


def _staff_roles(guild, st: dict) -> List[disnake.Role]:
    """Роли модерации: выбранные в /обращения_роль плюс админские роли сервера."""
    ids = set(_roles(st))
    try:
        ids |= {int(r) for r in (load_config().get("admin_role_ids") or [])}
        ids |= {int(r) for r in guild_cfg.role_ids("admin_role_ids", guild.id)}
    except Exception:
        pass
    out = []
    for rid in ids:
        role = guild.get_role(rid)
        if role is not None:
            out.append(role)
    return out


def _staff(inter, st: dict) -> bool:
    if is_admin(inter):
        return True
    author = getattr(inter, "author", None)
    if not isinstance(author, disnake.Member):
        return False
    mine = {role.id for role in author.roles}
    return bool(mine & set(_roles(st)))


def _cog(inter) -> Optional["Tickets"]:
    return inter.bot.get_cog("Tickets")


def _when(ts) -> str:
    try:
        return f"<t:{int(ts)}:f>"
    except Exception:
        return "—"


# ─────────────────────────── карточки ───────────────────────────

_STATUS = {
    "open": ("🟡  ЖДЁТ РЕШЕНИЯ", "error_color"),
    "taken": ("🟠  В РАБОТЕ", "warning_color"),
    "closed": ("🟢  ЗАКРЫТО", "success_color"),
}


def _ticket_embed(bot, guild, t: dict) -> disnake.Embed:
    status = t.get("status") or "open"
    head = _STATUS.get(status, _STATUS["open"])[0]
    e = card(f"🎫  ОБРАЩЕНИЕ #{int(t['id']):04d}  ·  {head}", color_key=COLOR, guild=guild)
    e.add_field(name="Кто подал", value=f"<@{t['by']}>", inline=True)
    e.add_field(name="На кого", value=clip(t.get("target") or "—", 200), inline=True)
    e.add_field(name="Открыто", value=_when(t.get("ts")), inline=True)
    if t.get("when"):
        e.add_field(name="Когда и где", value=clip(t["when"], 200), inline=False)
    e.add_field(name="Что случилось", value=clip(t.get("what") or "—", 1000), inline=False)
    if t.get("photos"):
        e.add_field(name="Скринов", value=str(t["photos"]), inline=True)
    if t.get("taken_by"):
        e.add_field(name="Взял в работу", value=f"<@{t['taken_by']}>", inline=True)
    if status == "closed":
        e.add_field(name="Итог", value=clip(t.get("result") or "—", 1000), inline=False)
        e.add_field(name="Закрыл", value=f"<@{t.get('closed_by') or 0}>  ·  "
                                        f"{_when(t.get('closed_ts'))}", inline=True)
    return e


def _panel_embed(bot, guild, st: dict) -> disnake.Embed:
    open_n = sum(1 for t in (st.get("tickets") or {}).values()
                 if (t.get("status") or "open") != "closed")
    roles = " ".join(role.mention for role in _staff_roles(guild, st)) or "_только администрация_"
    sections = [
        ("🎫  КАК ПОДАТЬ",
         "Нажми кнопку ниже — откроется форма.\n"
         "**На кого** жалоба, **что случилось**, **когда и где**, скрины — до трёх.\n\n"
         "> Обращение увидит только модерация, а не весь сервер."),
        ("🛡  КТО РЕШАЕТ",
         f"{roles}\n\n"
         "Под каждым обращением кнопки **«Взять в работу»** и **«Закрыть»**.\n"
         "Итог придёт автору в ЛС и уйдёт в логи."),
        ("📊  СЕЙЧАС",
         f"Открытых обращений: **{open_n}**"),
    ]
    return panel_embed("🎫  ЖАЛОБЫ И ОБРАЩЕНИЯ", sections, color_key=COLOR, guild=guild,
                       intro="*Пиши по делу: скрины и точное время решают быстрее слов.*")


# ─────────────────────────── кнопки ───────────────────────────

class PanelView(disnake.ui.View):
    """Витрина с кнопкой: обработчик — общий роутер on_button_click, поэтому живёт рестарт."""

    BRAND = {"hztk:open": ("hz_megaphone",)}

    def __init__(self, bot=None):
        super().__init__(timeout=None)
        brand.paint(bot, self, self.BRAND)

    @disnake.ui.button(label=BTN_OPEN, emoji="🎫", style=disnake.ButtonStyle.primary,
                       custom_id="hztk:open", row=0)
    async def open_case(self, button, inter: disnake.MessageInteraction):
        pass


class TicketView(disnake.ui.View):
    """Кнопки одной карточки: их ловит роутер, вьюхе не нужно переживать рестарт."""

    def __init__(self, tid: str, bot=None):
        super().__init__(timeout=None)
        self.add_item(disnake.ui.Button(label="Взять в работу", emoji="✋",
                                        style=disnake.ButtonStyle.primary,
                                        custom_id=f"hztk:take:{tid}", row=0))
        self.add_item(disnake.ui.Button(label="Закрыть", emoji="🔒",
                                        style=disnake.ButtonStyle.danger,
                                        custom_id=f"hztk:close:{tid}", row=0))


# ─────────────────────────── модалки ───────────────────────────

class TicketModal(disnake.ui.Modal):
    """Форма обращения: на кого, что случилось, когда и где, скрины."""

    def __init__(self):
        super().__init__(
            title="Жалоба / обращение",
            custom_id="hztkm:new",
            components=[
                disnake.ui.TextInput(
                    label="На кого жалоба", custom_id="target", max_length=100,
                    placeholder="Ник, @упоминание или «на ситуацию»"),
                disnake.ui.TextInput(
                    label="Что случилось", custom_id="what",
                    style=disnake.TextInputStyle.paragraph, max_length=900,
                    placeholder="По порядку: что произошло, кто участвовал, чем подтверждается"),
                disnake.ui.TextInput(
                    label="Когда и где", custom_id="when", required=False, max_length=100,
                    placeholder="Сегодня ~21:40, канал #general · можно пропустить"),
                disnake.ui.Label(
                    f"Скрины (до {MAX_PHOTOS})",
                    disnake.ui.FileUpload(custom_id="photos", min_values=0,
                                          max_values=MAX_PHOTOS, required=False),
                    description=f"png или jpg, до {MAX_PHOTO_MB} МБ каждый — можно пропустить"),
            ],
        )

    async def callback(self, inter: disnake.ModalInteraction):
        cog = _cog(inter)
        if cog is None:
            return await inter.response.send_message(
                embed=note_embed("❌ Модуль обращений не загружен — нужен рестарт бота.",
                                 "error", guild=inter.guild), ephemeral=True)
        shots = [a for a in (inter.resolved_values.get("photos") or []) if a is not None]
        files: List[disnake.File] = []
        for att in shots[:MAX_PHOTOS]:
            if not (att.content_type or "").startswith("image/"):
                return await inter.response.send_message(
                    embed=note_embed(f"❌ `{att.filename}` — не картинка. Прикрепи png или jpg.",
                                     "error", guild=inter.guild), ephemeral=True)
            if att.size > MAX_PHOTO_MB * 1024 * 1024:
                return await inter.response.send_message(
                    embed=note_embed(f"❌ `{att.filename}` больше {MAX_PHOTO_MB} МБ.",
                                     "error", guild=inter.guild), ephemeral=True)
            try:
                files.append(await att.to_file())
            except disnake.DiscordException:
                continue
        vals = inter.text_values
        await cog.submit(inter, (vals.get("target") or "").strip(),
                         (vals.get("what") or "").strip(),
                         (vals.get("when") or "").strip(), files)


class CloseModal(disnake.ui.Modal):
    def __init__(self, tid: str):
        self.tid = tid
        super().__init__(
            title=f"Закрыть обращение #{int(tid):04d}",
            custom_id=f"hztkm:close:{tid}",
            components=[disnake.ui.TextInput(
                label="Итог / причина", custom_id="result",
                style=disnake.TextInputStyle.paragraph, max_length=500,
                placeholder="Что решили и почему. Этот текст увидит автор.")],
        )

    async def callback(self, inter: disnake.ModalInteraction):
        cog = _cog(inter)
        if cog:
            await cog.close(inter, self.tid, (inter.text_values.get("result") or "").strip())


# ─────────────────────────── ког ───────────────────────────

class Tickets(commands.Cog):
    """Жалобы-тикеты: своя ветка каналов, приватный канал на обращение, модерация."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot

    def E(self, text: str) -> str:
        return brand.E(self.bot, text)

    # ── команды руководства ──

    @commands.slash_command(name="обращения",
                            description="Создать ветку жалоб: канал с кнопкой, логи и тикеты",
                            contexts=disnake.InteractionContextTypes(guild=True))
    async def tickets_setup(self, inter: disnake.ApplicationCommandInteraction):
        if inter.guild is None:
            return await inter.response.send_message(
                embed=note_embed("❌ Ветку собирают на сервере.", "error"), ephemeral=True)
        if not is_admin(inter):
            return await inter.response.send_message(
                embed=note_embed("❌ Нет доступа — команда для руководства.", "error",
                                 guild=inter.guild), ephemeral=True)
        await inter.response.defer(ephemeral=True)
        guild = inter.guild
        st = _srv(guild.id)
        staff = _staff_roles(guild, st)
        me = guild.me
        made: List[str] = []

        cat_ow = {guild.default_role: disnake.PermissionOverwrite(view_channel=True),
                  me: disnake.PermissionOverwrite(view_channel=True, send_messages=True,
                                                  manage_channels=True, manage_permissions=True)}
        cat_id = _chan(st, "category")
        cat = guild.get_channel(cat_id) if cat_id else None
        try:
            if cat is None:
                cat = await guild.create_category(CATEGORY, overwrites=cat_ow,
                                                  reason="Ветка жалоб")
                st["channels"]["category"] = cat.id
                made.append(f"категория «{cat.name}»")
        except disnake.DiscordException as error:
            return await inter.followup.send(
                embed=note_embed(f"❌ Не смог создать категорию: `{error}`. "
                                 "Проверь право «Управлять каналами» у бота.", "error",
                                 guild=guild), ephemeral=True)

        public = {guild.default_role: disnake.PermissionOverwrite(view_channel=True,
                                                                  send_messages=False,
                                                                  add_reactions=False),
                  me: disnake.PermissionOverwrite(view_channel=True, send_messages=True,
                                                  embed_links=True, attach_files=True,
                                                  manage_messages=True, manage_channels=True)}
        private = {guild.default_role: disnake.PermissionOverwrite(view_channel=False),
                   me: disnake.PermissionOverwrite(view_channel=True, send_messages=True,
                                                   embed_links=True, attach_files=True,
                                                   manage_channels=True)}
        for role in staff:
            public[role] = disnake.PermissionOverwrite(view_channel=True, send_messages=False)
            private[role] = disnake.PermissionOverwrite(view_channel=True, send_messages=False)

        for key, name in CHANNELS.items():
            ch = guild.get_channel(_chan(st, key))
            try:
                if ch is None:
                    ch = await guild.create_text_channel(
                        name, category=cat,
                        overwrites=private if key == "log" else public,
                        topic=("Итоги закрытых обращений" if key == "log"
                               else "Нажми кнопку — жалоба уйдёт только модерации"),
                        reason="Ветка жалоб")
                    st["channels"][key] = ch.id
                    made.append(ch.mention)
                else:
                    await ch.edit(category=cat,
                                  overwrites=private if key == "log" else public,
                                  reason="Ветка жалоб: права")
            except disnake.DiscordException as error:
                return await inter.followup.send(
                    embed=note_embed(f"❌ Канал «{name}» не создался: `{error}`.", "error",
                                     guild=guild), ephemeral=True)

        _put(guild.id, st)
        await self._post_panel(guild, st)

        text = ("✅ Ветка готова: " + ", ".join(made)) if made else "✅ Ветка уже стояла — обновил права и панель."
        text += (f"\n\n🎫 Подать жалобу: {guild.get_channel(_chan(st, 'panel')).mention}"
                 if guild.get_channel(_chan(st, "panel")) else "")
        await inter.followup.send(embed=note_embed(text, "success", guild=guild), ephemeral=True)

    @commands.slash_command(name="обращения_роль",
                            description="Роль модерации, которая видит и решает обращения",
                            contexts=disnake.InteractionContextTypes(guild=True))
    async def tickets_role(self, inter: disnake.ApplicationCommandInteraction,
                           role: disnake.Role = commands.Param(
                               name="роль", description="Роль модерации обращений")):
        if inter.guild is None:
            return await inter.response.send_message(
                embed=note_embed("❌ Роль выбирают на сервере.", "error"), ephemeral=True)
        if not is_admin(inter):
            return await inter.response.send_message(
                embed=note_embed("❌ Нет доступа.", "error", guild=inter.guild), ephemeral=True)
        st = _srv(inter.guild.id)
        ids = _roles(st)
        if role.id in ids:
            ids.remove(role.id)
            action = "🚫 Убрана"
        else:
            ids.append(role.id)
            action = "✅ Добавлена"
        st["roles"] = ids
        _put(inter.guild.id, st)
        await self._sync_perms(inter.guild, st)
        current = " ".join(f"<@&{r}>" for r in ids) or "_модерации нет — решает только администрация_"
        await inter.response.send_message(
            embed=note_embed(f"{action} роль модерации: {role.mention}\n\n"
                             f"Сейчас: {current}", "success", guild=inter.guild), ephemeral=True)

    # ── ветка ──

    async def _post_panel(self, guild, st: dict) -> None:
        ch = guild.get_channel(_chan(st, "panel"))
        if not isinstance(ch, disnake.TextChannel):
            return
        # Чистим только панель: логи — это журнал, его не трогаем.
        try:
            async for m in ch.history(limit=30):
                if m.author.id == guild.me.id:
                    await m.delete()
        except disnake.DiscordException:
            pass
        try:
            await ch.send(embed=_panel_embed(self.bot, guild, st), view=PanelView(self.bot))
        except disnake.DiscordException as error:
            print(f"⚠️ Панель обращений не отправилась: {error}", flush=True)

    async def _sync_perms(self, guild, st: dict) -> None:
        """Роль модерации могла смениться: обновляем категорию, логи и живые тикеты."""
        staff = _staff_roles(guild, st)
        cat = guild.get_channel(_chan(st, "category"))
        log = guild.get_channel(_chan(st, "log"))
        panel = guild.get_channel(_chan(st, "panel"))
        try:
            if isinstance(log, disnake.TextChannel):
                ow = {guild.default_role: disnake.PermissionOverwrite(view_channel=False),
                      guild.me: disnake.PermissionOverwrite(view_channel=True, send_messages=True,
                                                            embed_links=True, attach_files=True)}
                for role in staff:
                    ow[role] = disnake.PermissionOverwrite(view_channel=True, send_messages=False)
                await log.edit(overwrites=ow, reason="Обращения: роль модерации")
            if isinstance(panel, disnake.TextChannel):
                ow = {guild.default_role: disnake.PermissionOverwrite(view_channel=True,
                                                                      send_messages=False,
                                                                      add_reactions=False),
                      guild.me: disnake.PermissionOverwrite(view_channel=True, send_messages=True,
                                                            embed_links=True, attach_files=True,
                                                            manage_messages=True, manage_channels=True)}
                for role in staff:
                    ow[role] = disnake.PermissionOverwrite(view_channel=True, send_messages=False)
                await panel.edit(overwrites=ow, reason="Обращения: роль модерации")
        except disnake.DiscordException:
            pass

        for t in (st.get("tickets") or {}).values():
            if (t.get("status") or "open") == "closed":
                continue
            ch = guild.get_channel(int(t.get("chan") or 0))
            if not isinstance(ch, disnake.TextChannel):
                continue
            try:
                await ch.edit(overwrites=self._ticket_ow(guild, st, t), reason="Обращения: роль")
            except disnake.DiscordException:
                continue

    def _ticket_ow(self, guild, st: dict, t: dict) -> dict:
        me = guild.me
        ow = {guild.default_role: disnake.PermissionOverwrite(view_channel=False),
              me: disnake.PermissionOverwrite(view_channel=True, send_messages=True,
                                              embed_links=True, attach_files=True,
                                              read_message_history=True,
                                              manage_channels=True, manage_messages=True)}
        author = guild.get_member(int(t["by"]))
        if author is not None:
            closed = (t.get("status") or "open") == "closed"
            ow[author] = disnake.PermissionOverwrite(
                view_channel=True, send_messages=not closed, read_message_history=True,
                attach_files=not closed, add_reactions=not closed)
        for role in _staff_roles(guild, st):
            ow[role] = disnake.PermissionOverwrite(view_channel=True, send_messages=True,
                                                   read_message_history=True,
                                                   manage_messages=True)
        return ow

    # ── подача ──

    async def submit(self, inter, target: str, what: str, when: str,
                     files: Optional[List[disnake.File]] = None) -> None:
        guild = inter.guild
        if guild is None:
            return await inter.response.send_message(
                embed=note_embed("❌ Обращения подают на сервере.", "error"), ephemeral=True)
        if not target:
            return await inter.response.send_message(
                embed=note_embed("❌ Укажи, на кого жалоба.", "warning", guild=guild),
                ephemeral=True)
        if not what:
            return await inter.response.send_message(
                embed=note_embed("❌ Опиши, что случилось — по этому принимают решение.",
                                 "warning", guild=guild), ephemeral=True)
        st = _srv(guild.id)
        panel = guild.get_channel(_chan(st, "panel"))
        cat = guild.get_channel(_chan(st, "category"))
        if not isinstance(panel, disnake.TextChannel) or not isinstance(cat, disnake.CategoryChannel):
            return await inter.response.send_message(
                embed=note_embed("❌ Ветка ещё не собрана — руководству нужно вызвать `/обращения`.",
                                 "error", guild=guild), ephemeral=True)

        mine = [t for t in (st.get("tickets") or {}).values()
                if t.get("by") == inter.author.id and (t.get("status") or "open") != "closed"]
        if len(mine) >= MAX_OPEN_PER_USER:
            return await inter.response.send_message(
                embed=note_embed(f"❌ У тебя уже {len(mine)} открытых обращения. "
                                 "Дождись решения по ним.", "warning", guild=guild),
                ephemeral=True)

        st["seq"] = int(st.get("seq") or 0) + 1
        tid = str(st["seq"])
        t = {"id": tid, "by": int(inter.author.id), "target": target[:100],
             "what": what[:900], "when": when[:100], "ts": int(time.time()),
             "status": "open", "photos": len(files or [])}
        try:
            ch = await guild.create_text_channel(
                f"жалоба-{int(tid):04d}", category=cat,
                overwrites=self._ticket_ow(guild, st, t),
                topic=f"Обращение #{int(tid):04d} · автор {inter.author}",
                reason=f"Обращение #{int(tid):04d}")
        except disnake.DiscordException as error:
            return await inter.response.send_message(
                embed=note_embed(f"❌ Не смог создать канал обращения: `{error}`. "
                                 "Нужно право «Управлять каналами».", "error", guild=guild),
                ephemeral=True)

        t["chan"] = ch.id
        pings = " ".join(f"<@&{rid}>" for rid in _roles(st))
        try:
            msg = await ch.send(content=(pings or None),
                                embed=_ticket_embed(self.bot, guild, t),
                                view=TicketView(tid, self.bot), files=files or [],
                                allowed_mentions=disnake.AllowedMentions(
                                    roles=bool(pings), users=False, everyone=False))
        except disnake.DiscordException as error:
            try:
                await ch.delete(reason="Карточка не отправилась")
            except disnake.DiscordException:
                pass
            return await inter.response.send_message(
                embed=note_embed(f"❌ Карточка не отправилась: `{error}`.", "error",
                                 guild=guild), ephemeral=True)

        t["msg"] = msg.id
        st["tickets"][tid] = t
        self._trim(st)
        _put(guild.id, st)

        await inter.response.send_message(
            embed=note_embed(f"✅ Обращение #{int(tid):04d} создано: {ch.mention}\n\n"
                             "Дальше общайся там — канал видишь только ты и модерация.",
                             "success", guild=guild), ephemeral=True)

    def _trim(self, st: dict) -> None:
        tickets = st.get("tickets") or {}
        if len(tickets) <= MAX_TICKETS:
            return
        closed = sorted((t for t in tickets.values()
                         if (t.get("status") or "open") == "closed"),
                        key=lambda t: int(t["id"]))
        for old in closed[: len(tickets) - MAX_TICKETS]:
            tickets.pop(str(old["id"]), None)

    # ── модерация ──

    async def take(self, inter, tid: str) -> None:
        guild = inter.guild
        if guild is None:
            return await inter.response.send_message(
                embed=note_embed("❌ Только на сервере.", "error"), ephemeral=True)
        st = _srv(guild.id)
        if not _staff(inter, st):
            return await inter.response.send_message(
                embed=note_embed("❌ Решают только модерация и администрация.", "error",
                                 guild=guild), ephemeral=True)
        t = (st.get("tickets") or {}).get(tid)
        if not t:
            return await inter.response.send_message(
                embed=note_embed("❌ Обращение не найдено в журнале.", "error", guild=guild),
                ephemeral=True)
        status = t.get("status") or "open"
        if status == "closed":
            return await inter.response.send_message(
                embed=note_embed("❌ Обращение уже закрыто.", "warning", guild=guild),
                ephemeral=True)
        if status == "taken" and t.get("taken_by") != inter.author.id:
            return await inter.response.send_message(
                embed=note_embed(f"❌ Уже в работе у <@{t['taken_by']}>.", "warning",
                                 guild=guild), ephemeral=True)

        t["status"] = "taken"
        t["taken_by"] = int(inter.author.id)
        t["taken_ts"] = int(time.time())
        _put(guild.id, st)
        try:
            await inter.response.edit_message(embed=_ticket_embed(self.bot, guild, t),
                                              view=TicketView(tid, self.bot))
        except disnake.DiscordException:
            pass
        try:
            await inter.followup.send(
                embed=note_embed(f"✋ Обращение #{int(tid):04d} взял <@{inter.author.id}>.",
                                 "success", guild=guild))
        except disnake.DiscordException:
            pass

    async def close(self, inter, tid: str, result: str) -> None:
        guild = inter.guild
        if guild is None:
            return await inter.response.send_message(
                embed=note_embed("❌ Только на сервере.", "error"), ephemeral=True)
        st = _srv(guild.id)
        if not _staff(inter, st):
            return await inter.response.send_message(
                embed=note_embed("❌ Закрывают только модерация и администрация.", "error",
                                 guild=guild), ephemeral=True)
        t = (st.get("tickets") or {}).get(tid)
        if not t:
            return await inter.response.send_message(
                embed=note_embed("❌ Обращение не найдено.", "error", guild=guild), ephemeral=True)
        if (t.get("status") or "open") == "closed":
            return await inter.response.send_message(
                embed=note_embed("❌ Обращение уже закрыто.", "warning", guild=guild),
                ephemeral=True)
        if not result:
            return await inter.response.send_message(
                embed=note_embed("❌ Напиши итог — его увидит автор.", "warning", guild=guild),
                ephemeral=True)

        t.update({"status": "closed", "result": result[:500],
                  "closed_by": int(inter.author.id), "closed_ts": int(time.time())})
        _put(guild.id, st)

        # Сначала отвечаем модератору (модалка ждёт ответа 3 секунды), потом уже
        # дорабатываем канал, логи и ЛС — это может быть медленнее.
        if isinstance(inter, disnake.ModalInteraction):
            await inter.response.send_message(
                embed=note_embed(f"✅ Обращение #{int(tid):04d} закрыто. Автору ушёл итог в ЛС.",
                                 "success", guild=guild), ephemeral=True)
        else:
            try:
                await inter.response.send_message(
                    embed=note_embed(f"✅ Обращение #{int(tid):04d} закрыто.", "success",
                                     guild=guild), ephemeral=True)
            except disnake.DiscordException:
                pass

        ch = guild.get_channel(int(t.get("chan") or 0))
        if isinstance(ch, disnake.TextChannel):
            try:
                ow = self._ticket_ow(guild, st, t)
                await ch.edit(overwrites=ow, name=f"закрыто-{int(tid):04d}",
                              reason=f"Обращение #{int(tid):04d} закрыто")
            except disnake.DiscordException:
                pass
            try:
                msg = await ch.fetch_message(int(t.get("msg") or 0))
                await msg.edit(embed=_ticket_embed(self.bot, guild, t), view=None)
            except disnake.DiscordException:
                pass
            try:
                await ch.send(embed=note_embed(
                    f"🔒 Обращение закрыто <@{inter.author.id}>.\n\n**Итог:** {clip(result, 900)}",
                    "success", guild=guild))
            except disnake.DiscordException:
                pass

        await self._log(guild, st, t)
        await self._tell(guild, t)

    async def _log(self, guild, st: dict, t: dict) -> None:
        ch = guild.get_channel(_chan(st, "log"))
        if not isinstance(ch, disnake.TextChannel):
            return
        try:
            await ch.send(embed=_ticket_embed(self.bot, guild, t))
        except disnake.DiscordException:
            pass

    async def _tell(self, guild, t: dict) -> None:
        author = guild.get_member(int(t["by"]))
        if author is None:
            try:
                author = await self.bot.fetch_user(int(t["by"]))
            except disnake.DiscordException:
                author = None
        if author is None:
            print(f"🎫 Обращение #{t['id']}: автора не найти для ЛС", flush=True)
            return
        try:
            await author.send(embed=note_embed(
                f"🔒 Твоё обращение **#{int(t['id']):04d}** закрыто.\n\n"
                f"**Итог:** {clip(t.get('result') or '—', 900)}\n\n"
                f"Канал обращения остался у тебя — там вся переписка.",
                "success", guild=guild))
        except disnake.DiscordException:
            print(f"🎫 Обращение #{t['id']}: ЛС автору не открылось", flush=True)

    # ── роутер кнопок ──

    @commands.Cog.listener()
    async def on_button_click(self, inter: disnake.MessageInteraction):
        cid = str(getattr(inter.data, "custom_id", "") or "")
        if not cid.startswith("hztk:"):
            return
        parts = cid.split(":", 2)
        action = parts[1] if len(parts) > 1 else ""
        if action == "open":
            if inter.guild is None:
                return await inter.response.send_message(
                    embed=note_embed("❌ Обращения подают на сервере.", "error"), ephemeral=True)
            return await inter.response.send_modal(TicketModal())
        if action in ("take", "close") and len(parts) > 2:
            if action == "take":
                return await self.take(inter, parts[2])
            st = _srv(inter.guild.id) if inter.guild else _srv(0)
            if not _staff(inter, st):
                return await inter.response.send_message(
                    embed=note_embed("❌ Закрывают только модерация и администрация.",
                                     "error", guild=inter.guild), ephemeral=True)
            return await inter.response.send_modal(CloseModal(parts[2]))


def setup(bot: commands.Bot):
    bot.add_cog(Tickets(bot))
