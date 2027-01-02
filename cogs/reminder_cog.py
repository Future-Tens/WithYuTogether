"""提醒：每天或每週固定時間（或每月月底）在頻道發訊息，按「私訊提醒我」的人也會收到私訊。時間都是台灣時間。"""
import asyncio
import time

import discord
from discord import app_commands
from discord.ext import commands, tasks

from utils.reminder_db import EVERY_DAY, MONTH_END, TITLE_MAX, ReminderDB
from utils.runtime import data_path

WEEKDAYS = "一二三四五六日"
FORM_TIMEOUT = 840
ALL = ("on", "off", "edit", "remove")  # 頻道訊息的按鈕；編輯和刪除限管理員
NOT_FOUND = "⌛ 這個提醒已經被刪除了。"


def hour_label(h):
    period = "凌晨" if h < 6 else "早上" if h < 12 else "中午" if h == 12 else "下午" if h < 18 else "晚上"
    return f"{h:02d} 點（{period} {(h - 1) % 12 + 1} 點）"


def when_label(r):
    weekdays = "、".join(WEEKDAYS[int(d)] for d in r["days"] if d != MONTH_END)
    parts = [f"每週{weekdays}"] if weekdays else []
    if MONTH_END in r["days"]:
        parts.append("每月月底")
    days = "每天" if r["days"] == EVERY_DAY else "和".join(parts)
    return f"{days} {r['hour']:02d}:{r['minute']:02d}"


class ReminderButton(discord.ui.DynamicItem[discord.ui.Button], template=r"reminder:(?P<action>[a-z]+):(?P<id>[0-9]+)"):
    """重開機器人後仍然有效的按鈕，頻道和私訊裡都能按。"""

    def __init__(self, action, reminder_id):
        label, emoji, style = {
            "on": ("私訊提醒我", "🔔", discord.ButtonStyle.primary),
            "off": ("取消私訊提醒", None, discord.ButtonStyle.secondary),
            "edit": ("編輯提醒", "✏️", discord.ButtonStyle.secondary),
            "remove": ("刪除提醒", None, discord.ButtonStyle.danger),
        }.get(action, ("？", None, discord.ButtonStyle.secondary))
        super().__init__(discord.ui.Button(label=label, emoji=emoji, style=style,
                                           custom_id=f"reminder:{action}:{reminder_id}"))
        self.action, self.reminder_id = action, int(reminder_id)

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(match["action"], match["id"])

    async def callback(self, interaction):
        await interaction.client.get_cog("ReminderCog").on_action(interaction, self.action, self.reminder_id)


def buttons(reminder_id, *actions):
    view = discord.ui.View(timeout=None)
    for action in actions:
        view.add_item(ReminderButton(action, reminder_id))
    return view


def reminder_embed(r):
    embed = discord.Embed(title=f"⏰ {r['title']}", description=r["content"], color=discord.Color.blurple())
    embed.add_field(name="時間", value=f"{when_label(r)}（台灣時間）")
    embed.set_footer(text=f"編號 {r['id']}　想收到私訊的人，請按「私訊提醒我」")
    return embed


class ReminderForm(discord.ui.Modal):
    """設定或編輯提醒。form 是預設內容（欄位和資料表相同）；有 reminder_id 就是編輯。"""

    def __init__(self, cog, form=None, reminder_id=None):
        super().__init__(title="編輯提醒" if reminder_id else "設定提醒", timeout=FORM_TIMEOUT)
        self.cog, self.reminder_id = cog, reminder_id
        form = form or {}
        days, minute = form.get("days", EVERY_DAY), form.get("minute", 0)
        self.name = discord.ui.TextInput(max_length=TITLE_MAX, default=form.get("title"), placeholder="例如：每日簽到")
        self.content = discord.ui.TextInput(max_length=1000, style=discord.TextStyle.paragraph,
                                            default=form.get("content"), placeholder="時間到時，機器人會照這段內容發訊息")
        self.days = discord.ui.Select(
            placeholder="每天", required=False, min_values=0, max_values=8,
            options=[discord.SelectOption(label=f"星期{d}", value=str(i), default=days != EVERY_DAY and str(i) in days)
                     for i, d in enumerate(WEEKDAYS)]
            + [discord.SelectOption(label="每月月底", description="每個月的最後一天", value=MONTH_END,
                                    default=MONTH_END in days)])
        self.hour = discord.ui.Select(placeholder="選擇幾點", options=[
            discord.SelectOption(label=hour_label(h), value=str(h), default=h == form.get("hour")) for h in range(24)])
        # 從舊檔案搬過來的提醒可能不是 5 的倍數，編輯時要保留
        self.minute = discord.ui.Select(options=[
            discord.SelectOption(label=f"{m:02d} 分", value=str(m), default=m == minute)
            for m in sorted({*range(0, 60, 5), minute})])
        for text, item, description in (
                ("提醒標題", self.name, None), ("提醒內容", self.content, None),
                ("哪幾天", self.days, "可以選好幾天，不選就是每天"), ("幾點", self.hour, "台灣時間"),
                ("幾分", self.minute, None)):
            self.add_item(discord.ui.Label(text=text, component=item, description=description))

    async def on_submit(self, interaction):
        days = "".join(sorted(self.days.values))
        if not days or EVERY_DAY in days:  # 七天都選就是每天，月底也包含在內
            days = EVERY_DAY
        await self.cog.submit(interaction, {
            "title": self.name.value.strip(), "content": self.content.value.strip(),
            "days": days, "hour": int(self.hour.values[0]), "minute": int(self.minute.values[0])}, self.reminder_id)


class RefillView(discord.ui.View):
    """表單有問題時，帶著原本的內容重新填寫。"""

    def __init__(self, cog, form, reminder_id):
        super().__init__(timeout=FORM_TIMEOUT)
        self.cog, self.form, self.reminder_id = cog, form, reminder_id

    @discord.ui.button(label="重新填寫", emoji="✏️")
    async def refill(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(ReminderForm(self.cog, self.form, self.reminder_id))


class RemoveView(discord.ui.View):
    """確認刪除。message 是按下「刪除提醒」的那則訊息，刪除後收掉它的按鈕。"""

    def __init__(self, cog, reminder_id, message):
        super().__init__(timeout=FORM_TIMEOUT)
        self.cog, self.reminder_id, self.message = cog, reminder_id, message

    @discord.ui.button(label="確定刪除", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        r = self.cog.db.remove(interaction.guild_id, self.reminder_id)
        await interaction.response.edit_message(content="✅ 已刪除提醒。" if r else NOT_FOUND, view=None)
        if r:
            await self.cog.delete_card(r)
        if r is None or str(self.message.id) != r["message_id"]:
            try:
                await self.message.edit(view=None)
            except discord.HTTPException:
                pass


class ReminderCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.db = ReminderDB()

    async def cog_load(self):
        try:
            count, bad = self.db.import_json(data_path("reminders.json"), int(time.time()))
            if count or bad:
                print(f"📦 已把 {count} 個提醒從 reminders.json 搬進資料庫")
            for rem in bad:
                print(f"⚠️ 這個提醒的格式不對，沒有搬：{rem}")
        except (OSError, ValueError, AttributeError) as e:  # 檔案壞掉時不影響新的提醒
            print(f"❌ reminders.json 搬移失敗：{e!r}")
        self.bot.add_dynamic_items(ReminderButton)
        self.tick_loop.start()

    async def cog_unload(self):
        self.tick_loop.cancel()
        self.bot.remove_dynamic_items(ReminderButton)

    async def cog_app_command_error(self, interaction, error):
        if isinstance(error, app_commands.MissingPermissions):
            return await interaction.response.send_message("❌ 只有管理員可以設定提醒。", ephemeral=True)
        raise error

    # ---------- 指令 ----------

    @app_commands.command(name="設定提醒", description="填表單設定提醒，時間到會發在這個頻道 (管理員)")
    @app_commands.guild_only()
    @app_commands.checks.has_permissions(administrator=True)
    async def set_reminder(self, interaction: discord.Interaction):
        perms = interaction.app_permissions
        can_send = (perms.send_messages_in_threads if isinstance(interaction.channel, discord.Thread)
                    else perms.send_messages)
        if not (perms.view_channel and can_send):
            return await interaction.response.send_message(
                "❌ 我在這個頻道沒有發言權限，沒辦法發提醒。請先調整權限，或換一個頻道。", ephemeral=True)
        await interaction.response.send_modal(ReminderForm(self))

    async def submit(self, interaction, form, reminder_id=None):
        """檢查表單，然後新增或更新提醒；有問題就讓他帶著原本的內容重填。"""
        if not (form["title"] and form["content"]):
            return await interaction.response.send_message(
                "❌ 標題和內容都要填，不能只有空白。", view=RefillView(self, form, reminder_id), ephemeral=True)
        now = int(time.time())
        if reminder_id is None:
            r = self.db.add(interaction.guild_id, interaction.channel_id, now=now, **form)
            await interaction.response.send_message(embed=reminder_embed(r), view=buttons(r["id"], *ALL))
            return self.db.set_message(r["id"], (await interaction.original_response()).id)
        result = self.db.edit(reminder_id, now=now, **form)
        if result is None:
            return await interaction.response.send_message(NOT_FOUND, ephemeral=True)
        before, after = result
        if interaction.message and str(interaction.message.id) == after["message_id"]:
            await interaction.response.edit_message(embed=reminder_embed(after))
        else:
            await interaction.response.send_message("✅ 已更新提醒。", embed=reminder_embed(after), ephemeral=True)
            await self._card(after, lambda m: m.edit(embed=reminder_embed(after)))
        if when_label(before) != when_label(after):
            text = f"🕘 **{after['title']}**的提醒時間改成 {when_label(after)}（台灣時間）。"
            await asyncio.gather(*(self._dm(after, u, text) for u in self.db.subscribers(reminder_id)))

    async def _card(self, r, action):
        """對設定完成時發的那則訊息做 action；訊息或頻道已經不在就略過。"""
        if not r["message_id"]:
            return
        try:
            channel = await self._channel(r)
            await action(channel.get_partial_message(int(r["message_id"])))
        except discord.NotFound:
            pass
        except discord.HTTPException as e:
            print(f"⚠️ 提醒 #{r['id']} 的設定訊息處理失敗：{e}")

    async def delete_card(self, r):
        await self._card(r, lambda m: m.delete())

    async def _channel(self, r):
        channel_id = int(r["channel_id"])
        return self.bot.get_channel(channel_id) or await self.bot.fetch_channel(channel_id)

    @app_commands.command(name="提醒列表", description="查看這個伺服器所有提醒的編號和標題")
    @app_commands.guild_only()
    async def list_reminders(self, interaction: discord.Interaction):
        lines = []
        for r in self.db.list(interaction.guild_id):
            channel = interaction.guild.get_channel_or_thread(int(r["channel_id"]))
            # 看不到那個頻道的人，不顯示裡面的提醒；頻道不見的只給管理員看
            if (channel.permissions_for(interaction.user).view_channel if channel
                    else interaction.permissions.administrator):
                lines.append(f"`#{r['id']}`　{r['title']}")
        embed = discord.Embed(title="⏰ 提醒列表", color=discord.Color.blurple(),
                              description="\n".join(lines[:50]) or "目前沒有任何提醒。")
        if len(lines) > 50:
            embed.set_footer(text=f"還有 {len(lines) - 50} 個沒有列出來")
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @app_commands.command(name="刪除提醒", description="用編號或標題刪除提醒 (管理員)")
    @app_commands.guild_only()
    @app_commands.rename(text="提醒")
    @app_commands.describe(text="輸入編號或標題，也可以從清單選")
    @app_commands.checks.has_permissions(administrator=True)
    async def remove_reminder(self, interaction: discord.Interaction, text: str):
        found, removed = self.db.find(interaction.guild_id, text), None
        if len(found) > 1:
            ids = "、".join(f"#{r['id']}" for r in found)
            message = f"⚠️ 有 {len(found)} 個提醒都叫這個標題（{ids}），請改用編號刪除。"
        elif found and (removed := self.db.remove(interaction.guild_id, found[0]["id"])):
            message = f"✅ 已刪除提醒 #{removed['id']}：**{removed['title']}**"
        else:
            message = "❌ 找不到這個編號或標題的提醒。"
        await interaction.response.send_message(message, ephemeral=True)
        if removed:
            await self.delete_card(removed)

    @remove_reminder.autocomplete("text")
    async def remove_autocomplete(self, interaction: discord.Interaction, current: str):
        if not interaction.permissions.administrator:
            return []
        names = [(f"#{r['id']}　{r['title']}", str(r["id"])) for r in self.db.list(interaction.guild_id)]
        return [app_commands.Choice(name=n, value=i) for n, i in names if current.casefold() in n.casefold()][:25]

    # ---------- 按鈕 ----------

    async def on_action(self, interaction, action, reminder_id):
        r = self.db.get(reminder_id)
        if action in ("edit", "remove"):
            reply = lambda text, **kw: interaction.response.send_message(text, ephemeral=True, **kw)
            if not interaction.permissions.administrator:
                return await reply("❌ 只有管理員可以編輯或刪除提醒。")
            if r is None:
                return await reply(NOT_FOUND)
            if action == "edit":
                return await interaction.response.send_modal(ReminderForm(self, r, reminder_id))
            return await reply(f"確定要刪除**{r['title']}**（{when_label(r)}）嗎？",
                               view=RemoveView(self, reminder_id, interaction.message))
        await interaction.response.defer(ephemeral=True, thinking=True)
        if r is None:
            return await interaction.followup.send(NOT_FOUND)
        if action == "off":
            done = self.db.unsubscribe(reminder_id, interaction.user.id)
            return await interaction.followup.send("🔕 已取消，之後不會再私訊你。" if done else "👀 你沒有開啟這個提醒的私訊。")
        if not self.db.subscribe(reminder_id, interaction.user.id):
            return await interaction.followup.send("👌 你已經開啟這個提醒的私訊了。")
        # 先私訊一次，確認他收得到
        try:
            await interaction.user.send(f"🔔 已開啟私訊提醒：**{r['title']}**，{when_label(r)}（台灣時間）",
                                        view=buttons(reminder_id, "off"))
        except discord.HTTPException:
            self.db.unsubscribe(reminder_id, interaction.user.id)
            return await interaction.followup.send(
                "❌ 我沒辦法私訊你。請到伺服器的「隱私設定」打開「私人訊息」，再按一次。")
        await interaction.followup.send(f"🔔 好的！**{r['title']}**會在{when_label(r)}（台灣時間）私訊提醒你。")

    # ---------- 發送 ----------

    async def _dm(self, r, user_id, text):
        guild = self.bot.get_guild(int(r["guild_id"]))
        if guild is None:
            return
        try:
            member = guild.get_member(user_id) or await guild.fetch_member(user_id)
            await member.send(text, view=buttons(r["id"], "off"))
        except discord.NotFound:  # 已經離開伺服器
            self.db.unsubscribe(r["id"], user_id)
        except discord.HTTPException as e:
            print(f"⚠️ 提醒 #{r['id']} 私訊失敗：{e}")

    async def _fire(self, r):
        """在頻道和私訊照內容原樣發送，不加任何前綴。"""
        try:
            channel = await self._channel(r)
            await channel.send(r["content"], view=buttons(r["id"], *ALL))
        except discord.HTTPException as e:
            print(f"⚠️ 提醒 #{r['id']} 發送失敗：{e}")
        await asyncio.gather(*(self._dm(r, u, r["content"]) for u in r["users"]))

    @tasks.loop(seconds=20)
    async def tick_loop(self):
        try:
            due = self.db.tick(int(time.time()))
        except Exception as e:  # 一次失敗不要讓整個迴圈停掉
            return print(f"❌ 提醒檢查失敗：{e!r}")
        # 各發各的，一個失敗不影響其他提醒
        for r, result in zip(due, await asyncio.gather(*map(self._fire, due), return_exceptions=True)):
            if isinstance(result, Exception):
                print(f"❌ 提醒 #{r['id']} 失敗：{result!r}")

    @tick_loop.before_loop
    async def before_tick(self):
        await self.bot.wait_until_ready()


async def setup(bot):
    await bot.add_cog(ReminderCog(bot))
