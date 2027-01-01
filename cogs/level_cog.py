"""聊天等級：在伺服器聊天拿經驗、升級。數值在 data/level.json，升級換身分組見 docs/TODO.md。"""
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


class LevelCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            self.cfg = json.load(f)
        self.db = LevelDB()
        self._last_gain = {}  # (伺服器, 成員) → 上次拿經驗的時間；重啟後歸零沒關係

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if message.guild is None or message.author.bot or message.webhook_id:
            return
        if message.type not in (discord.MessageType.default, discord.MessageType.reply):
            return  # 加入伺服器、釘選等系統訊息不算
        key, now = (message.guild.id, message.author.id), time.monotonic()
        last = self._last_gain.get(key)
        if last is not None and now - last < self.cfg["cooldown"]:
            return
        self._last_gain[key] = now
        before, after = self.db.add_xp(*key, random.randint(self.cfg["xp_min"], self.cfg["xp_max"]))
        if after > before:
            await self._notify(message, after)

    async def _notify(self, message, level):
        notify, channel_id = self.db.get_settings(message.guild.id)
        if not notify:
            return
        channel = message.guild.get_channel_or_thread(channel_id) if channel_id else message.channel
        if channel is None:
            return  # 指定的頻道被刪掉了
        try:
            await channel.send(f"🎉 恭喜 {message.author.mention} 升到 **Lv.{level}**！",
                               allowed_mentions=discord.AllowedMentions.none(), silent=True)
        except discord.HTTPException:
            pass  # 沒有發言權限，不影響經驗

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
                f"💬 {member.display_name} 還沒有經驗，在伺服器聊天就會開始累積。", ephemeral=True)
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
            return await interaction.response.send_message("💬 還沒有人有經驗，開始聊天吧！", ephemeral=True)
        lines = [f"{MEDALS.get(i, f'`{i}.`')} <@{r['user_id']}>　**Lv.{progress(r['xp'])[0]}**　{r['xp']:,} 經驗"
                 for i, r in enumerate(rows, 1)]
        embed = discord.Embed(title="🏆 聊天等級排行榜", description="\n".join(lines), color=discord.Color.gold())
        if me := self.db.get_user(interaction.guild_id, interaction.user.id):
            embed.set_footer(text=f"你的排名：第 {me['rank']} 名")
        await interaction.response.send_message(embed=embed)

    @app_commands.command(name="設定等級", description="設定升級通知要不要發、發在哪裡")
    @app_commands.guild_only()
    @app_commands.default_permissions(manage_guild=True)
    @app_commands.rename(mode="通知", channel="頻道")
    @app_commands.describe(mode="升級通知；都不填則查看目前的設定", channel="選「指定頻道」時，通知要發在哪個頻道")
    @app_commands.choices(mode=[app_commands.Choice(name="在聊天的頻道", value="here"),
                                app_commands.Choice(name="指定頻道", value="channel"),
                                app_commands.Choice(name="關閉", value="off")])
    async def settings(self, interaction: discord.Interaction, mode: str | None = None,
                       channel: discord.TextChannel | None = None):
        reply = lambda text: interaction.response.send_message(text, ephemeral=True)
        if channel and mode in (None, "channel"):
            perms = channel.permissions_for(interaction.guild.me)
            if not (perms.view_channel and perms.send_messages):
                return await reply(f"❌ 我在 {channel.mention} 沒有發言權限，請先調整頻道權限。")
            self.db.set_settings(interaction.guild_id, True, channel.id)
        elif mode == "channel":
            return await reply("❌ 請在「頻道」選擇要發通知的頻道。")
        elif mode:
            self.db.set_settings(interaction.guild_id, mode == "here", None)
        notify, channel_id = self.db.get_settings(interaction.guild_id)
        where = "關閉（選一個頻道就會開啟）" if not notify else f"發在 <#{channel_id}>" if channel_id else "發在成員聊天的頻道"
        await reply(f"{'✅ 已更新。' if mode or channel else ''}升級通知：**{where}**")


async def setup(bot):
    await bot.add_cog(LevelCog(bot))
