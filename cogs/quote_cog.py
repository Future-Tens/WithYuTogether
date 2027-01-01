"""群友名言集：對訊息按右鍵收藏，隨機抽、排行，每天自動貼一句。"""
import time
import traceback
from datetime import datetime

import discord
from discord import app_commands
from discord.ext import commands, tasks

from utils.quote_db import TPE, QuoteDB

POST_HOUR = 12  # 每日名言在幾點貼（UTC+8）
RANK_SIZE = 10
MEDALS = {1: "🥇", 2: "🥈", 3: "🥉"}


class QuoteButton(discord.ui.DynamicItem[discord.ui.Button],
                  template=r"quote:(?P<action>again|del|delok|back):(?P<quote_id>\d+):(?P<author_id>\d+)"):
    """名言下面的按鈕，bot 重啟後仍可使用。author_id = 只抽這個人的名言，0 = 不限。"""
    STYLES = {
        "again": ("再抽一句", "🎲", discord.ButtonStyle.primary),
        "del": ("刪除", "🗑️", discord.ButtonStyle.secondary),
        "delok": ("確定刪除", "🗑️", discord.ButtonStyle.danger),
        "back": ("取消", None, discord.ButtonStyle.secondary),
    }

    def __init__(self, action, quote_id, author_id=0):
        label, emoji, style = self.STYLES[action]
        super().__init__(discord.ui.Button(label=label, emoji=emoji, style=style,
                                           custom_id=f"quote:{action}:{quote_id}:{author_id}"))
        self.action, self.quote_id, self.author_id = action, quote_id, author_id

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(match["action"], int(match["quote_id"]), int(match["author_id"]))

    async def callback(self, interaction):
        await interaction.client.get_cog("QuoteCog").on_button(interaction, self.action, self.quote_id, self.author_id)


def buttons(*actions, quote_id, author_id=0):
    view = discord.ui.View(timeout=None)
    for action in actions:
        view.add_item(QuoteButton(action, quote_id, author_id))
    return view


def quote_embed(q, title=None):
    embed = discord.Embed(title=title, description=q["content"], color=discord.Color.teal())
    link = f"https://discord.com/channels/{q['guild_id']}/{q['channel_id']}/{q['message_id']}"
    embed.add_field(name="", value=f"— <@{q['author_id']}>・<t:{q['said_at']}:D>・[原訊息]({link})")
    embed.set_footer(text=f"{q['author_name']} 的名言 #{q['id']}")
    return embed


def can_show(source, target):
    """看得到 target 頻道的身分組是不是也都看得到 source，避免把私密頻道的話貼到公開頻道。"""
    if source is None or target is None:
        return False
    source, target = (getattr(c, "parent", None) or c for c in (source, target))  # 討論串看母頻道
    return source.id == target.id or all(
        source.permissions_for(role).view_channel
        for role in target.guild.roles if target.permissions_for(role).view_channel)


class QuoteCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.db = QuoteDB()
        self.menu = app_commands.ContextMenu(name="收藏名言", callback=self.save_quote)

    async def cog_load(self):
        self.bot.add_dynamic_items(QuoteButton)
        self.bot.tree.add_command(self.menu)
        self.daily_loop.start()

    async def cog_unload(self):
        self.daily_loop.cancel()
        self.bot.tree.remove_command(self.menu.name, type=self.menu.type)
        self.bot.remove_dynamic_items(QuoteButton)

    def _channels(self, guild, target):
        """可以在 target 頻道顯示的名言來源頻道。"""
        return [c for c in self.db.channels(guild.id) if can_show(guild.get_channel_or_thread(c), target)]

    # ---------- 收藏 ----------

    @app_commands.guild_only()
    async def save_quote(self, interaction: discord.Interaction, message: discord.Message):
        error = None
        if message.author.bot or message.webhook_id:
            error = "🤖 機器人的訊息不能收藏。"
        elif message.type not in (discord.MessageType.default, discord.MessageType.reply) or not message.content.strip():
            error = "❌ 只能收藏有文字的訊息。"
        elif isinstance(interaction.channel, discord.Thread) and interaction.channel.is_private():
            error = "🔒 私人討論串的訊息不能收藏。"
        if error:
            return await interaction.response.send_message(error, ephemeral=True)
        said_at = int(message.created_at.timestamp())
        quote_id = self.db.add(interaction.guild_id, message.channel.id, message.id, message.author.id,
                               message.author.display_name, interaction.user.id, message.content,
                               said_at, int(time.time()))
        if quote_id is None:
            old = self.db.find(interaction.guild_id, message.id)
            text = "🚫 本人刪除過這則名言，不能再收藏。" if old and old["blocked"] else "📌 這則已經收藏過了。"
            return await interaction.response.send_message(text, ephemeral=True)
        await interaction.response.send_message(
            f"📌 {interaction.user.mention} 收藏了一則名言！",
            embed=quote_embed(self.db.get(interaction.guild_id, quote_id)),
            view=buttons("del", quote_id=quote_id), allowed_mentions=discord.AllowedMentions.none())

    # ---------- 抽名言、按鈕 ----------

    @app_commands.command(name="名言", description="隨機抽一句群友的名言")
    @app_commands.guild_only()
    @app_commands.rename(member="成員")
    @app_commands.describe(member="只抽這個人的名言；不填就是所有人")
    async def quote(self, interaction: discord.Interaction, member: discord.Member | None = None):
        author_id = member.id if member else 0
        q = self.db.draw(interaction.guild_id, self._channels(interaction.guild, interaction.channel), author_id)
        if q is None:
            who = f"{member.display_name} 還沒有" if member else "還沒有"
            return await interaction.response.send_message(
                f"📭 {who}可以在這裡顯示的名言。對訊息按右鍵 →「應用程式」→「收藏名言」就能收藏。", ephemeral=True)
        await interaction.response.send_message(
            embed=quote_embed(q), view=buttons("again", "del", quote_id=q["id"], author_id=author_id))

    async def on_button(self, interaction, action, quote_id, author_id):
        if action == "again":
            q = self.db.draw(interaction.guild_id, self._channels(interaction.guild, interaction.channel),
                             author_id, exclude=quote_id)
            if q is None:
                return await interaction.response.send_message("📭 已經沒有名言可以抽了。", ephemeral=True)
            return await interaction.response.edit_message(
                embed=quote_embed(q), view=buttons("again", "del", quote_id=q["id"], author_id=author_id))

        q = self.db.get(interaction.guild_id, quote_id)
        if q is None:
            return await interaction.response.edit_message(content="🗑️ 這則名言已經刪除了。", embed=None, view=None)
        user_id = str(interaction.user.id)
        if user_id not in (q["author_id"], q["saved_by"]) and not interaction.permissions.manage_messages:
            return await interaction.response.send_message("❌ 只有說話的本人、收藏的人和管理員可以刪除。", ephemeral=True)
        if action == "del":
            await interaction.response.edit_message(
                view=buttons("delok", "back", quote_id=quote_id, author_id=author_id))
        elif action == "back":
            await interaction.response.edit_message(
                view=buttons("again", "del", quote_id=quote_id, author_id=author_id))
        else:
            self.db.delete(quote_id, by_author=user_id == q["author_id"])
            await interaction.response.edit_message(content="🗑️ 這則名言已經刪除了。", embed=None, view=None)

    @app_commands.command(name="名言排行", description="看誰的話最常被收藏")
    @app_commands.guild_only()
    async def leaderboard(self, interaction: discord.Interaction):
        rows = self.db.leaderboard(interaction.guild_id, RANK_SIZE)
        if not rows:
            return await interaction.response.send_message("📭 還沒有人的話被收藏。", ephemeral=True)
        lines = [f"{MEDALS.get(i, f'`{i}.`')} <@{r['author_id']}>　**{r['n']}** 句" for i, r in enumerate(rows, 1)]
        await interaction.response.send_message(embed=discord.Embed(
            title="🏆 名言排行榜", description="\n".join(lines), color=discord.Color.gold()))

    # ---------- 每日名言 ----------

    @app_commands.command(name="設定名言", description="設定每天自動貼一句名言的頻道")
    @app_commands.guild_only()
    @app_commands.default_permissions(manage_guild=True)
    @app_commands.rename(channel="頻道", off="關閉")
    @app_commands.describe(channel="每天中午貼在哪個頻道；都不填則查看目前的設定", off="選 True 關閉每日名言")
    async def settings(self, interaction: discord.Interaction, channel: discord.TextChannel | None = None,
                       off: bool = False):
        if off:
            self.db.set_daily(interaction.guild_id, None, 0)
            text = "🔕 已關閉每日名言。"
        elif channel:
            perms = channel.permissions_for(interaction.guild.me)
            if perms.view_channel and perms.send_messages and perms.embed_links:
                self.db.set_daily(interaction.guild_id, channel.id, int(time.time()))
                text = f"✅ 從明天開始，每天 {POST_HOUR}:00 在 {channel.mention} 貼一句名言。"
            else:
                text = f"❌ 我在 {channel.mention} 需要「傳送訊息」和「嵌入連結」權限，請先調整。"
        else:
            current = self.db.get_daily(interaction.guild_id)
            text = f"📜 每日名言：每天 {POST_HOUR}:00 貼在 <#{current}>。" if current else "📜 每日名言目前是關閉的。"
        await interaction.response.send_message(text, ephemeral=True)

    @tasks.loop(minutes=1)
    async def daily_loop(self):
        now = int(time.time())
        if datetime.fromtimestamp(now, TPE).hour < POST_HOUR:
            return
        try:
            due = self.db.take_due(now)
        except Exception:
            traceback.print_exc()  # 下一分鐘再試，不讓迴圈停掉
            return
        for guild_id, channel_id in due:
            try:
                await self._post_daily(guild_id, channel_id, now)
            except Exception:
                traceback.print_exc()  # 一個伺服器失敗不影響其他伺服器

    @daily_loop.before_loop
    async def _before_daily(self):
        await self.bot.wait_until_ready()

    async def _post_daily(self, guild_id, channel_id, now):
        guild = self.bot.get_guild(guild_id)
        channel = guild and guild.get_channel(channel_id)
        if not channel:
            return
        q, anniversary = self.db.draw_daily(guild_id, self._channels(guild, channel), now)
        if q is None:
            return
        years = datetime.fromtimestamp(now, TPE).year - datetime.fromtimestamp(q["said_at"], TPE).year
        title = f"📜 {years} 年前的今天" if anniversary else "📜 今日名言"
        await channel.send(embed=quote_embed(q, title), view=buttons("again", "del", quote_id=q["id"]))


async def setup(bot):
    await bot.add_cog(QuoteCog(bot))
