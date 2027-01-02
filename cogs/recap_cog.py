"""年度回顧的資料收集：每年年初的快照、聊天則數。回顧畫面之後再做。"""
import time
import traceback
from collections import Counter

import discord
from discord import app_commands
from discord.ext import commands, tasks

from utils.recap_db import RecapDB, local


class ChatPrivacyView(discord.ui.View):
    """確認停止或恢復統計。"""

    def __init__(self, cog, optout):
        super().__init__(timeout=120)
        self.cog = cog
        self.remove_item(self.opt_out if optout else self.opt_in)

    @discord.ui.button(label="停止統計並刪除我的資料", emoji="🗑️", style=discord.ButtonStyle.danger)
    async def opt_out(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.cog.forget(interaction.guild_id, interaction.user.id)
        await interaction.response.edit_message(
            content="🔕 已停止統計，你在這個伺服器的聊天統計也刪除了。想恢復時再用一次 `/聊天隱私`。", view=None)

    @discord.ui.button(label="重新開始統計", emoji="💬", style=discord.ButtonStyle.success)
    async def opt_in(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.cog.db.chat_opt_in(interaction.guild_id, interaction.user.id)
        await interaction.response.edit_message(content="💬 已重新開始統計，從 0 開始累積。", view=None)


class RecapCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.db = RecapDB()
        self.pending = Counter()  # (伺服器, 成員, 日期, 小時) → 還沒寫進資料庫的則數

    async def cog_load(self):
        self.tick_loop.start()

    async def cog_unload(self):
        self.tick_loop.cancel()
        self.flush()  # 正常關機時把最後一分鐘的也存起來

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if message.guild is None or message.author.bot or message.webhook_id:
            return
        if message.type not in (discord.MessageType.default, discord.MessageType.reply):
            return  # 加入伺服器、釘選等系統訊息不算
        t = local(time.time())
        self.pending[message.guild.id, message.author.id, t.date().isoformat(), t.hour] += 1

    def flush(self):
        if self.pending:
            self.db.add_messages(self.pending)
            self.pending.clear()  # 寫入成功才清掉，失敗就留到下一分鐘再試

    def forget(self, guild_id, user_id):
        for key in [k for k in self.pending if k[:2] == (guild_id, user_id)]:
            del self.pending[key]
        self.db.chat_opt_out(guild_id, user_id)

    @tasks.loop(minutes=1)
    async def tick_loop(self):
        for job in (self.flush, self.snapshot):
            try:
                job()
            except Exception:
                traceback.print_exc()  # 下一分鐘再試，不讓迴圈停掉

    def snapshot(self):
        now = int(time.time())
        count = self.db.snapshot(now)
        if count is not None:
            print(f"📸 已存下 {local(now).year} 年的年初快照（{count} 筆）")

    @tick_loop.before_loop
    async def _before_tick(self):
        await self.bot.wait_until_ready()  # 等所有 cog 都建好資料表

    @app_commands.command(name="聊天隱私", description="停止或恢復統計自己的聊天則數")
    @app_commands.guild_only()
    async def privacy(self, interaction: discord.Interaction):
        optout = self.db.is_chat_optout(interaction.guild_id, interaction.user.id)
        if optout:
            text = "🔕 目前**沒有**統計你的聊天則數。"
        else:
            text = ("💬 目前**有**統計你在這個伺服器每天和各時段發了幾則訊息，年底做年度回顧用。**不會記錄聊天內容。**\n"
                    "停止後會刪除你的舊統計，無法復原。聊天等級不受影響。")
        await interaction.response.send_message(text, view=ChatPrivacyView(self, optout), ephemeral=True)


async def setup(bot):
    await bot.add_cog(RecapCog(bot))
