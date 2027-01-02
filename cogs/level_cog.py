"""聊天等級：在管理員設定的頻道聊天拿經驗、升級。數值在 data/level.json，升級換身分組見 docs/TODO.md。"""
import json
import random
import time

import discord
from discord import app_commands
from discord.ext import commands

from utils.level_db import LevelDB, progress

CONFIG_PATH = "data/level.json"
MEDALS = {1: "🥇", 2: "🥈", 3: "🥉"}
BAR_SIZE = 10


def bar(current, need):
    filled = current * BAR_SIZE // need
    return "🟩" * filled + "⬜" * (BAR_SIZE - filled)


class ChannelView(discord.ui.View):
    """選擇哪些頻道計算經驗，選完就儲存。"""

    def __init__(self, cog, guild):
        super().__init__(timeout=300)
        self.cog = cog
        # 已經被刪掉的頻道不能當預設值
        self.pick.default_values = [c for i in cog.channels(guild.id) if (c := guild.get_channel(i))]

    @discord.ui.select(cls=discord.ui.ChannelSelect, placeholder="選擇頻道（可以選好幾個）", min_values=0, max_values=25,
                       channel_types=[discord.ChannelType.text, discord.ChannelType.news, discord.ChannelType.forum,
                                      discord.ChannelType.voice, discord.ChannelType.stage_voice])
    async def pick(self, interaction: discord.Interaction, select: discord.ui.ChannelSelect):
        self.cog.set_channels(interaction.guild_id, [c.id for c in select.values])
        await interaction.response.edit_message(content=f"✅ 已更新。\n{self.cog.channels_text(interaction.guild)}",
                                                view=ChannelView(self.cog, interaction.guild))


class LevelCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            self.cfg = json.load(f)
        self.db = LevelDB()
        self._channels = {}   # 伺服器 → 計算經驗的頻道；每則訊息都要看，所以不每次讀資料庫
        self._last_gain = {}  # (伺服器, 成員) → 上次拿經驗的時間；重啟後歸零沒關係

    def channels(self, guild_id):
        if guild_id not in self._channels:
            self._channels[guild_id] = self.db.get_channels(guild_id)
        return self._channels[guild_id]

    def set_channels(self, guild_id, channel_ids):
        self.db.set_channels(guild_id, channel_ids)
        self._channels[guild_id] = self.db.get_channels(guild_id)

    def channels_text(self, guild):
        ids = [i for i in self.channels(guild.id) if guild.get_channel(i)]
        if not ids:
            return "💤 還沒設定計算經驗的頻道，目前在哪裡聊天都不會拿經驗。"
        return "💬 在這些頻道（和底下的討論串）聊天會拿經驗：" + "、".join(f"<#{i}>" for i in sorted(ids))

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if message.guild is None or message.author.bot or message.webhook_id:
            return
        if message.type not in (discord.MessageType.default, discord.MessageType.reply):
            return  # 加入伺服器、釘選等系統訊息不算
        # 討論串看它所屬的頻道
        channel_id = message.channel.parent_id if isinstance(message.channel, discord.Thread) else message.channel.id
        if channel_id not in self.channels(message.guild.id):
            return
        key, now = (message.guild.id, message.author.id), time.monotonic()
        last = self._last_gain.get(key)
        if last is not None and now - last < self.cfg["cooldown"]:
            return
        self._last_gain[key] = now
        before, after = self.db.add_xp(*key, random.randint(self.cfg["xp_min"], self.cfg["xp_max"]))
        if after > before:
            await self._notify(message, after)

    async def _notify(self, message, level):
        """依設定私訊本人，或發在指定的頻道。發不出去就不通知，不會改用另一種方式。"""
        notify, channel_id = self.db.get_notify(message.guild.id)
        if not notify:
            return
        try:
            if channel_id is None:
                await message.author.send(f"🎉 恭喜！你在 **{message.guild.name}** 升到 **Lv.{level}** 了！", silent=True)
            elif channel := message.guild.get_channel_or_thread(channel_id):
                await channel.send(f"🎉 恭喜 {message.author.mention} 升到 **Lv.{level}**！",
                                   allowed_mentions=discord.AllowedMentions.none(), silent=True)
        except discord.HTTPException:
            pass

    @app_commands.command(name="等級", description="查看聊天等級和經驗")
    @app_commands.guild_only()
    @app_commands.rename(member="成員")
    @app_commands.describe(member="要查看誰；不填就是自己")
    async def level(self, interaction: discord.Interaction, member: discord.Member | None = None):
        member = member or interaction.user
        if member.bot:
            return await interaction.response.send_message("🤖 機器人沒有等級。", ephemeral=True)
        row = self.db.get_user(interaction.guild_id, member.id)
        if row is None:
            return await interaction.response.send_message(
                f"{member.display_name} 還沒有經驗。\n{self.channels_text(interaction.guild)}", ephemeral=True)
        level, current, need = progress(row["xp"])
        embed = discord.Embed(
            title=f"Lv.{level}", color=discord.Color.blurple(),
            description=f"{bar(current, need)}\n{current:,} / {need:,} 經驗，再 {need - current:,} 升級")
        embed.set_author(name=member.display_name, icon_url=member.display_avatar.url)
        embed.add_field(name="排名", value=f"第 {row['rank']} 名")
        embed.add_field(name="累積經驗", value=f"{row['xp']:,}")
        embed.set_footer(text=f"每 {self.cfg['cooldown']} 秒最多拿一次經驗，每次 {self.cfg['xp_min']}～{self.cfg['xp_max']}")
        await interaction.response.send_message(embed=embed)

    @app_commands.command(name="等級排行", description="這個伺服器的聊天等級排行榜")
    @app_commands.guild_only()
    async def leaderboard(self, interaction: discord.Interaction):
        rows = self.db.leaderboard(interaction.guild_id, self.cfg["rank_size"])
        if not rows:
            return await interaction.response.send_message(f"還沒有人有經驗。\n{self.channels_text(interaction.guild)}", ephemeral=True)
        lines = [f"{MEDALS.get(i, f'`{i}.`')} <@{r['user_id']}>　**Lv.{progress(r['xp'])[0]}**　{r['xp']:,} 經驗"
                 for i, r in enumerate(rows, 1)]
        embed = discord.Embed(title="🏆 聊天等級排行榜", description="\n".join(lines), color=discord.Color.gold())
        if me := self.db.get_user(interaction.guild_id, interaction.user.id):
            embed.set_footer(text=f"你的排名：第 {me['rank']} 名")
        await interaction.response.send_message(embed=embed)

    @app_commands.command(name="設定等級", description="設定升級通知：私訊本人、發在這個頻道，或關閉")
    @app_commands.guild_only()
    @app_commands.default_permissions(manage_guild=True)
    @app_commands.rename(mode="通知")
    @app_commands.describe(mode="不填則查看目前的設定")
    @app_commands.choices(mode=[app_commands.Choice(name="私訊升級的人", value="dm"),
                                app_commands.Choice(name="發在這個頻道（大家都看得到）", value="here"),
                                app_commands.Choice(name="關閉", value="off")])
    async def settings(self, interaction: discord.Interaction, mode: str | None = None):
        if mode == "here":
            perms = interaction.app_permissions
            can_send = (perms.send_messages_in_threads if isinstance(interaction.channel, discord.Thread)
                        else perms.send_messages)
            if not (perms.view_channel and can_send):
                return await interaction.response.send_message(
                    "❌ 我在這個頻道沒有發言權限，請先調整權限，或換一個頻道。", ephemeral=True)
        if mode:
            self.db.set_notify(interaction.guild_id, mode != "off", interaction.channel_id if mode == "here" else None)
        notify, channel_id = self.db.get_notify(interaction.guild_id)
        state = "關閉" if not notify else f"發在 <#{channel_id}>" if channel_id else "私訊升級的人"
        await interaction.response.send_message(f"{'✅ 已更新。' if mode else ''}升級通知：**{state}**\n{self.channels_text(interaction.guild)}", ephemeral=True)

    @app_commands.command(name="設定等級頻道", description="選擇在哪些頻道聊天才會拿經驗，沒有設定就都不算")
    @app_commands.guild_only()
    @app_commands.default_permissions(manage_guild=True)
    async def settings_channels(self, interaction: discord.Interaction):
        await interaction.response.send_message(
            f"{self.channels_text(interaction.guild)}\n從選單勾選要計算的頻道，全部取消就是都不算。已經累積的經驗不受影響。",
            view=ChannelView(self, interaction.guild), ephemeral=True)


async def setup(bot):
    await bot.add_cog(LevelCog(bot))
