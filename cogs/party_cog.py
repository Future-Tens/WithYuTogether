"""揪團：發起活動、按鈕報名、額滿候補、開始前私訊提醒。"""
import asyncio
import time
import unicodedata
from datetime import datetime, timedelta, timezone

import discord
from discord import app_commands
from discord.ext import commands, tasks

from utils.party_db import MAX_OPEN, MAX_WAITING, PartyDB

TPE = timezone(timedelta(hours=8))
MIN_SIZE, MAX_SIZE = 2, 25
DAYS = 25            # 日期選單列出幾天；Discord 的選單最多 25 個選項
MINUTES = (0, 30)
TRIP_MAX_DAYS = 365  # 擋掉打錯年份
FORM_TIMEOUT = 840   # 「重新填寫」按鈕的有效時間
CLOSED = "⌛ 這個揪團已經截止了。"


def date_options(now, chosen):
    """從今天開始的日期選項，預設選今天。"""
    today = datetime.fromtimestamp(now, TPE).date()
    days = [today + timedelta(days=i) for i in range(DAYS)]
    chosen = chosen if chosen in [d.isoformat() for d in days] else today.isoformat()
    return [discord.SelectOption(
        label=f"{('今天 ', '明天 ', '後天 ')[i] if i < 3 else ''}{d.month}/{d.day}（{'一二三四五六日'[d.weekday()]}）",
        value=d.isoformat(), default=d.isoformat() == chosen) for i, d in enumerate(days)]


def trip_label(ts):
    d = datetime.fromtimestamp(ts, TPE)
    return f"{d:%Y/%m/%d}（{'一二三四五六日'[d.weekday()]}）"


def parse_date(text, *formats):
    """照格式轉成 UTC+8 的時間；格式不對或沒有這一天就回傳 None。"""
    text = " ".join(unicodedata.normalize("NFKC", text).split())
    for fmt in formats:
        try:
            return datetime.strptime(text, fmt).replace(tzinfo=TPE)
        except ValueError:
            pass
    return None


def timestamp(t):
    try:
        return int(t.timestamp())
    except (ValueError, OverflowError, OSError):
        return 0


def parse_deadline(text):
    """「2027/01/08 21:00」；只寫日期就是到那天的 23:59。"""
    if t := parse_date(text, "%Y/%m/%d %H:%M"):
        return timestamp(t)
    t = parse_date(text, "%Y/%m/%d")
    return timestamp(t.replace(hour=23, minute=59)) if t else None


def when_label(party):
    return trip_label(party["starts_at"]) if party["kind"] == "trip" else f"<t:{party['starts_at']}:f>"


def hour_label(h):
    period = "凌晨" if h < 6 else "早上" if h < 12 else "中午" if h == 12 else "下午" if h < 18 else "晚上"
    return f"{h:02d} 點（{period} {(h - 1) % 12 + 1} 點）"


def number_options(numbers, label, chosen):
    return [discord.SelectOption(label=label(n), value=str(n), default=str(n) == chosen) for n in numbers]


def mentions(user_ids, sep=" "):
    return sep.join(f"<@{u}>" for u in user_ids)


def party_url(party):
    return f"https://discord.com/channels/{party['guild_id']}/{party['channel_id']}/{party['message_id']}"


def only(user_ids):
    """只通知這些人；揪團內容裡就算寫了 @ 也不會通知到別人。"""
    return discord.AllowedMentions(everyone=False, roles=False, replied_user=False,
                                   users=[discord.Object(u) for u in user_ids])


class PartyButton(discord.ui.DynamicItem[discord.ui.Button], template=r"party:(?P<action>[a-z]+):(?P<id>[0-9]+)"):
    """重開機器人後仍然有效的按鈕。"""

    def __init__(self, action, party_id, *, label=None, emoji=None, style=discord.ButtonStyle.secondary):
        super().__init__(discord.ui.Button(label=label, emoji=emoji, style=style,
                                           custom_id=f"party:{action}:{party_id}"))
        self.action, self.party_id = action, int(party_id)

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(match["action"], match["id"])

    async def callback(self, interaction):
        await interaction.client.get_cog("PartyCog").on_action(interaction, self.action, self.party_id)


def party_view(party):
    if party["status"] != "open":
        return None
    view = discord.ui.View(timeout=None)
    full = len(party["members"]) >= party["size"]
    if not party["closed"]:
        view.add_item(PartyButton("join", party["id"], label="我要候補" if full else "我要參加", emoji="✋",
                                  style=discord.ButtonStyle.primary if full else discord.ButtonStyle.success))
    view.add_item(PartyButton("leave", party["id"], label="取消參加"))
    view.add_item(PartyButton("edit", party["id"], label="編輯揪團", emoji="✏️"))
    view.add_item(PartyButton("cancel", party["id"], label="取消活動", style=discord.ButtonStyle.danger))
    return view


def party_embed(party):
    members, waiting, size, ts = party["members"], party["waiting"], party["size"], party["starts_at"]
    trip = party["kind"] == "trip"
    lack = size - len(members)
    state, color = {
        "cancelled": ("🚫 已取消", discord.Color.dark_grey()),
        "started": ("🏁 已結束" if trip else "🏁 已開始，報名截止", discord.Color.dark_grey()),
    }.get(party["status"], (f"還缺 **{lack}** 人", discord.Color.green()) if lack
          else ("✅ 已額滿，可以排候補", discord.Color.gold()))
    if party["status"] == "open" and party["closed"]:
        state, color = f"🔒 報名已截止，共 {len(members)} 人", discord.Color.gold()
    embed = discord.Embed(title=f"{'🧳' if trip else '📣'} {party['title']}", description=state, color=color)
    if trip:
        embed.add_field(name="日期", value=trip_label(ts), inline=False)
        embed.add_field(name="截止報名", value=f"<t:{party['close_at']}:f>（<t:{party['close_at']}:R>）", inline=False)
    else:
        embed.add_field(name="時間", value=f"<t:{ts}:f>（<t:{ts}:R>）", inline=False)
    if party["voice_id"]:
        embed.add_field(name="語音頻道", value=f"<#{party['voice_id']}>", inline=False)
    if party["note"]:
        embed.add_field(name="備註", value=party["note"], inline=False)
    embed.add_field(name=f"參加者 {len(members)} / {size}", inline=False, value="\n".join(
        f"{i}. <@{u}>{' 👑' if str(u) == party['host_id'] else ''}" for i, u in enumerate(members, 1)))
    if waiting:
        embed.add_field(name=f"候補 {len(waiting)}", value=mentions(waiting, "、"), inline=False)
    if party["status"] == "open":
        if trip:
            if party["remind_at"]:
                same_day = ts - party["remind_at"] < 86400
                embed.set_footer(text=f"{'當天 08:00' if same_day else '前一天 18:00'} 私訊提醒參加者")
        else:
            when = "開始時" if party["remind_at"] == ts else "開始前 10 分鐘"
            embed.set_footer(text=f"{when}私訊提醒參加者")
    return embed


def party_form(party):
    """把揪團轉成表單的預設內容，編輯時用。"""
    t = datetime.fromtimestamp(party["starts_at"], TPE)
    form = {"kind": party["kind"], "title": party["title"], "size": str(party["size"])}
    if party["kind"] == "trip":
        return {**form, "date": f"{t:%Y/%m/%d}", "note": party["note"],
                "deadline": f"{datetime.fromtimestamp(party['close_at'], TPE):%Y/%m/%d %H:%M}"}
    return {**form, "date": t.date().isoformat(), "hour": str(t.hour), "minute": str(t.minute)}


def make_form(cog, form, party_id=None):
    return (TripForm if form["kind"] == "trip" else PartyForm)(cog, form, party_id)


def size_input(form):
    return discord.ui.TextInput(max_length=5, default=form.get("size"), placeholder="請輸入數字，例如：4")


SIZE_HELP = f"請輸入數字 {MIN_SIZE}～{MAX_SIZE}，包含發起人"


class TripForm(discord.ui.Modal):
    """發起或編輯出遊的表單，不問幾點出發。"""

    def __init__(self, cog, form, party_id=None):
        super().__init__(title="編輯出遊" if party_id else "發起出遊", timeout=FORM_TIMEOUT)
        self.cog, self.party_id = cog, party_id
        example = datetime.fromtimestamp(time.time(), TPE) + timedelta(days=7)
        self.name = discord.ui.TextInput(max_length=100, default=form.get("title"), placeholder="例如：宜蘭兩天一夜")
        self.date = discord.ui.TextInput(max_length=12, default=form.get("date"), placeholder=f"例如：{example:%Y/%m/%d}")
        self.deadline = discord.ui.TextInput(max_length=20, default=form.get("deadline"),
                                             placeholder=f"例如：{example - timedelta(days=2):%Y/%m/%d} 21:00")
        self.size = size_input(form)
        self.note = discord.ui.TextInput(max_length=500, default=form.get("note"), required=False,
                                         style=discord.TextStyle.paragraph, placeholder="例如：集合地點、交通、費用，不填也可以")
        for text, item, description in (
                ("要去哪裡", self.name, None), ("日期", self.date, "格式：YYYY/MM/DD"),
                ("截止報名時間", self.deadline, "格式：YYYY/MM/DD HH:MM，不能晚於出遊當天"),
                ("總共幾個人", self.size, SIZE_HELP), ("備註", self.note, None)):
            self.add_item(discord.ui.Label(text=text, component=item, description=description))

    async def on_submit(self, interaction):
        await self.cog.submit(interaction, {
            "kind": "trip", "title": self.name.value.strip(), "date": self.date.value.strip(),
            "deadline": self.deadline.value.strip(),
            "size": self.size.value.strip(), "note": self.note.value.strip()}, self.party_id)


class PartyForm(discord.ui.Modal):
    """發起或編輯揪團的表單（Discord 最多 5 格）。form 是預設內容；有 party_id 就是編輯。"""

    def __init__(self, cog, form, party_id=None):
        super().__init__(title="編輯揪團" if party_id else "發起揪團", timeout=FORM_TIMEOUT)
        self.cog, self.party_id = cog, party_id
        self.name = discord.ui.TextInput(max_length=100, default=form.get("title"), placeholder="例如：打牌、看電影")
        self.date = discord.ui.Select(options=date_options(time.time(), form.get("date")))
        self.hour = discord.ui.Select(placeholder="選擇幾點", options=number_options(
            range(24), hour_label, form.get("hour")))
        self.minute = discord.ui.Select(options=number_options(
            MINUTES, lambda n: f"{n:02d} 分", form.get("minute", str(MINUTES[0]))))
        self.size = size_input(form)
        for text, item, description in (
                ("要做什麼", self.name, None), ("日期", self.date, "半夜 12 點以後請選隔天"), ("幾點", self.hour, None),
                ("幾分", self.minute, None),
                ("總共幾個人", self.size, SIZE_HELP)):
            self.add_item(discord.ui.Label(text=text, component=item, description=description))

    async def on_submit(self, interaction):
        await self.cog.submit(interaction, {
            "kind": "normal", "title": self.name.value.strip(), "date": self.date.values[0], "hour": self.hour.values[0],
            "minute": self.minute.values[0], "size": self.size.value.strip()}, self.party_id)


class DetailForm(discord.ui.Modal, title="語音頻道和備註"):
    """放不進第一張表單的選填欄位。"""

    def __init__(self, cog, party):
        super().__init__(timeout=FORM_TIMEOUT)
        self.cog, self.party_id = cog, party["id"]
        self.voice = discord.ui.ChannelSelect(
            channel_types=[discord.ChannelType.voice], required=False, min_values=0, placeholder="不選也可以",
            default_values=[discord.Object(int(party["voice_id"]), type=discord.abc.GuildChannel)]
            if party["voice_id"] else [])
        self.note = discord.ui.TextInput(max_length=500, default=party["note"], required=False,
                                         style=discord.TextStyle.paragraph, placeholder="不填也可以")
        self.add_item(discord.ui.Label(text="在哪個語音頻道集合", component=self.voice))
        self.add_item(discord.ui.Label(text="備註", component=self.note))

    async def on_submit(self, interaction):
        voice_id = self.voice.values[0].id if self.voice.values else None
        party = self.cog.db.set_detail(self.party_id, voice_id, self.note.value.strip(), int(time.time()))
        if party is None:
            return await interaction.response.send_message(CLOSED, ephemeral=True)
        await interaction.response.edit_message(content="✅ 已更新揪團。", view=None)
        await self.cog.refresh(party)


class RefillView(discord.ui.View):
    """表單填錯時，帶著原本的內容重新填寫。"""

    def __init__(self, cog, form, party_id=None):
        super().__init__(timeout=FORM_TIMEOUT)
        self.cog, self.form, self.party_id = cog, form, party_id

    @discord.ui.button(label="重新填寫", emoji="✏️")
    async def refill(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(make_form(self.cog, self.form, self.party_id))


class PartyCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.db = PartyDB()

    async def cog_load(self):
        self.bot.add_dynamic_items(PartyButton)
        self.tick_loop.start()

    async def cog_unload(self):
        self.tick_loop.cancel()
        self.bot.remove_dynamic_items(PartyButton)

    # ---------- 指令 ----------

    @app_commands.command(name="揪團", description="填表單發起揪團，讓大家按按鈕報名")
    @app_commands.guild_only()
    async def create(self, interaction: discord.Interaction):
        await self._open(interaction, "normal")

    @app_commands.command(name="出遊", description="填表單揪大家出遊，可以設定截止報名時間")
    @app_commands.guild_only()
    async def create_trip(self, interaction: discord.Interaction):
        await self._open(interaction, "trip")

    async def _open(self, interaction, kind):
        perms = interaction.app_permissions
        can_send = (perms.send_messages_in_threads if isinstance(interaction.channel, discord.Thread)
                    else perms.send_messages)
        if not (perms.view_channel and can_send):
            return await interaction.response.send_message(
                "❌ 我沒有在這個頻道發訊息的權限，沒辦法更新報名名單。請換一個頻道。", ephemeral=True)
        await interaction.response.send_modal(make_form(self, {"kind": kind}))

    async def submit(self, interaction, form, party_id=None):
        """檢查表單，然後發起或更新揪團；有問題就讓他帶著原本的內容重填。"""
        now = int(time.time())
        trip = form["kind"] == "trip"
        close_at = None
        if trip:
            day = parse_date(form["date"], "%Y/%m/%d")
            starts_at = timestamp(day.replace(hour=23, minute=59)) if day else None
            close_at = parse_deadline(form["deadline"])
        else:
            starts_at = int(datetime.fromisoformat(form["date"]).replace(
                hour=int(form["hour"]), minute=int(form["minute"]), tzinfo=TPE).timestamp())
        old = self.db.get(party_id) if party_id else None
        try:
            size = int(form["size"])  # 全形數字也可以
        except ValueError:
            size = None
        error = party = None
        if not form["title"]:
            error = f"❌ 請填寫{'要去哪裡' if trip else '要做什麼'}。"
        elif size is None:
            error = "❌ 人數請輸入數字，例如 4。"
        elif not MIN_SIZE <= size <= MAX_SIZE:
            error = f"❌ 人數要在 {MIN_SIZE}～{MAX_SIZE} 之間，包含發起人。"
        elif starts_at is None:
            error = "❌ 日期格式不對，或是沒有這一天。請照 YYYY/MM/DD 填寫，例如 2027/01/05。"
        elif trip and starts_at <= now:
            error = "❌ 這個日期已經過了。"
        elif trip and starts_at > now + TRIP_MAX_DAYS * 86400:
            error = "❌ 最多只能揪一年內的出遊，請檢查年份。"
        elif trip and close_at is None:
            error = "❌ 截止報名時間的格式不對。請照 YYYY/MM/DD HH:MM 填寫，例如 2027/01/05 21:00。"
        elif trip and close_at > starts_at:
            error = "❌ 截止報名時間不能晚於出遊當天。"
        elif trip and close_at <= now and not (old and old["close_at"] == close_at):  # 截止後改備註不用改截止時間
            error = "❌ 截止報名時間已經過了。"
        elif starts_at <= now:
            error = "❌ 這個時間已經過了。如果是半夜 12 點以後，日期要選隔天。"
        elif party_id:
            return await self._save_edit(interaction, party_id, form["title"], size, starts_at, now, form.get("note"), close_at)
        else:
            party = self.db.create(interaction.guild_id, interaction.channel_id, interaction.user.id,
                                   form["title"], size, starts_at, now, form["kind"], form.get("note"), close_at)
            if party is None:
                error = f"❌ 你已經有 {MAX_OPEN} 個揪團在進行了，請先取消一個再重新填寫。"
        if error:
            return await interaction.response.send_message(
                error, view=RefillView(self, form, party_id), ephemeral=True)
        try:
            await interaction.response.send_message(embed=party_embed(party), view=party_view(party))
            message = await interaction.original_response()
        except BaseException:
            self.db.cancel(party["id"], now)
            raise
        self.db.set_message(party["id"], message.id)

    async def _save_edit(self, interaction, party_id, title, size, starts_at, now, note, close_at):
        result = self.db.edit(party_id, title, size, starts_at, now, note, close_at)
        if result is None:
            return await interaction.response.send_message(CLOSED, ephemeral=True)
        before, after = result
        if interaction.message and str(interaction.message.id) == after["message_id"]:
            # 出遊的表單是直接從揪團訊息打開的，這時要更新的就是那則訊息
            await interaction.response.edit_message(embed=party_embed(after), view=party_view(after))
        else:
            await interaction.response.edit_message(content="✅ 已更新揪團。", view=None)
            await self.refresh(after)
        if after["starts_at"] != before["starts_at"]:
            others = [u for u in after["members"] + after["waiting"] if u != interaction.user.id]
            await self._notify(after, f"🕘 **{title}**的時間改成 {when_label(after)}。", others)
        await self._notify(after, f"🎉 **{title}**的人數增加，你從候補變成參加者了！",
                           [u for u in after["members"] if u in before["waiting"]])
        await self._notify(after, f"⚠️ **{title}**的人數減少，你變成候補了。",
                           [u for u in after["waiting"] if u in before["members"]])

    @app_commands.command(name="揪團列表", description="查看這個伺服器還在報名的揪團")
    @app_commands.guild_only()
    async def list_parties(self, interaction: discord.Interaction):
        lines = []
        for p in self.db.open_parties(interaction.guild_id, int(time.time())):
            channel = interaction.guild.get_channel_or_thread(int(p["channel_id"]))
            # 看不到那個頻道的人，不顯示裡面的揪團
            if not p["message_id"] or channel is None or not channel.permissions_for(interaction.user).view_channel:
                continue
            lack = p["size"] - len(p["members"])
            lines.append(f"{'🧳' if p['kind'] == 'trip' else '📣'} **{p['title']}**　{f'缺 {lack} 人' if lack else '已額滿'}\n"
                         f"{when_label(p)}　<@{p['host_id']}>　[前往報名]({party_url(p)})")
        embed = discord.Embed(title="📣 揪團列表", color=discord.Color.green(),
                              description="\n\n".join(lines[:10]) or "目前沒有揪團，用 `/揪團` 或 `/出遊` 發起一個吧！")
        if len(lines) > 10:
            embed.set_footer(text=f"還有 {len(lines) - 10} 個沒有列出來")
        await interaction.response.send_message(embed=embed, ephemeral=True)

    # ---------- 按鈕 ----------

    async def on_action(self, interaction, action, party_id):
        reply = lambda text, **kw: interaction.response.send_message(text, ephemeral=True, **kw)
        now, user = int(time.time()), interaction.user
        if action == "join":
            result, party = self.db.join(party_id, user.id, now)
            if result in ("joined", "waiting"):
                return await interaction.response.edit_message(embed=party_embed(party), view=party_view(party))
            return await reply({"already": "👌 你已經參加了。", "full": f"❌ 候補也滿了（{MAX_WAITING} 人）。",
                                "closed": CLOSED}[result])
        if action == "leave":
            result, party, promoted = self.db.leave(party_id, user.id, now)
            if result != "left":
                return await reply({"host": "👑 你是發起人，不能退出。不辦了請按「取消活動」。",
                                    "absent": "👀 你沒有參加這個揪團。", "closed": CLOSED}[result])
            await interaction.response.edit_message(embed=party_embed(party), view=party_view(party))
            if promoted:
                await self._notify(party, f"🎉 有人退出，你從候補變成**{party['title']}**的參加者了！", [promoted])
            return
        # edit：選要改哪些；editmain / editmore：打開表單；cancel：先確認；cancelgo：真的取消
        party = self.db.get(party_id)
        if party is None or party["status"] != "open" or party["starts_at"] <= now:
            return await reply(CLOSED)
        if str(user.id) != party["host_id"] and not interaction.permissions.manage_guild:
            return await reply("❌ 只有發起人和管理員可以編輯或取消。")
        if action == "editmain" or action == "edit" and party["kind"] == "trip":
            return await interaction.response.send_modal(make_form(self, party_form(party), party_id))
        if action == "editmore":
            return await interaction.response.send_modal(DetailForm(self, party))
        view = discord.ui.View(timeout=None)
        if action == "edit":
            view.add_item(PartyButton("editmain", party_id, label="內容、時間、人數", style=discord.ButtonStyle.primary))
            view.add_item(PartyButton("editmore", party_id, label="語音頻道、備註"))
            return await reply(f"✏️ 要修改**{party['title']}**的哪些地方？", view=view)
        if action == "cancel":
            view.add_item(PartyButton("cancelgo", party_id, label="確定取消", style=discord.ButtonStyle.danger))
            return await reply(f"確定要取消**{party['title']}**嗎？會通知參加和候補的人。", view=view)
        party = self.db.cancel(party_id, now)
        if party is None:
            return await reply(CLOSED)
        await interaction.response.edit_message(content="🚫 已取消活動。", view=None)
        await self.refresh(party)
        await self._notify(party, f"🚫 **{party['title']}**（{when_label(party)}）取消了。",
                           [u for u in party["members"] + party["waiting"] if u != user.id])

    # ---------- 提醒 ----------

    async def _channel(self, party):
        channel_id = int(party["channel_id"])
        return self.bot.get_channel(channel_id) or await self.bot.fetch_channel(channel_id)

    async def _dm(self, user_id, text):
        """回傳有沒有私訊成功。"""
        try:
            await (await self.bot.create_dm(discord.Object(user_id))).send(text)
            return True
        except discord.HTTPException:
            return False

    async def _notify(self, party, text, user_ids):
        """私訊每個人；沒開放私訊的人，改在揪團的頻道 @ 他。"""
        if not user_ids:
            return
        link = f"\n{party_url(party)}" if party["message_id"] else ""
        sent = await asyncio.gather(*(self._dm(u, text + link) for u in user_ids))
        failed = [u for u, ok in zip(user_ids, sent) if not ok]
        if not failed:
            return
        try:
            channel = await self._channel(party)
            reference = None
            if party["message_id"]:
                reference = discord.MessageReference(message_id=int(party["message_id"]), channel_id=channel.id,
                                                     fail_if_not_exists=False)
            await channel.send(f"{text}\n{mentions(failed)}", reference=reference, allowed_mentions=only(failed))
        except discord.HTTPException as e:
            print(f"⚠️ 揪團 #{party['id']} 通知失敗：{e}")

    async def refresh(self, party):
        if not party["message_id"]:
            return
        try:
            channel = await self._channel(party)
            await channel.get_partial_message(int(party["message_id"])).edit(
                embed=party_embed(party), view=party_view(party))
        except discord.HTTPException as e:
            print(f"⚠️ 揪團 #{party['id']} 更新失敗：{e}")

    @tasks.loop(seconds=30)
    async def tick_loop(self):
        try:
            remind, changed = self.db.tick(int(time.time()))
            today = datetime.fromtimestamp(time.time(), TPE).date()
            for p in remind:
                where = f"，在 <#{p['voice_id']}> 集合" if p["voice_id"] else ""
                lack = p["size"] - len(p["members"])
                text = f"⏰ **{p['title']}** <t:{p['starts_at']}:R> 開始{where}！"
                if p["kind"] == "trip":
                    day = "今天" if datetime.fromtimestamp(p["starts_at"], TPE).date() == today else "明天"
                    text = f"🧳 **{p['title']}** 就是{day} {when_label(p)}！"
                    if p["note"]:
                        text += f"\n備註：{p['note']}"
                if lack:
                    text += f"\n目前還缺 {lack} 人。"
                await self._notify(p, text, p["members"])
            for p in changed:
                await self.refresh(p)
        except Exception as e:  # 一次失敗不要讓整個迴圈停掉
            print(f"❌ 揪團提醒失敗：{e!r}")

    @tick_loop.before_loop
    async def before_tick(self):
        await self.bot.wait_until_ready()

    # 揪團訊息被刪掉就當作取消

    @commands.Cog.listener()
    async def on_raw_message_delete(self, payload):
        if payload.guild_id:
            self.db.cancel_by_message([payload.message_id])

    @commands.Cog.listener()
    async def on_raw_bulk_message_delete(self, payload):
        self.db.cancel_by_message(payload.message_ids)


async def setup(bot):
    await bot.add_cog(PartyCog(bot))
