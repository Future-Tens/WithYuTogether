"""語音陪伴榜：每分鐘看一次誰在語音頻道，統計個人時數和兩個人一起的時數。"""
import time
import traceback

import discord
from discord import app_commands
from discord.ext import commands, tasks

from utils.voice_db import VoiceDB, month_key

RANK_SIZE = 10
PARTNER_SIZE = 3
MEDALS = {1: "🥇", 2: "🥈", 3: "🥉"}
KINDS = {"time": "時數", "pair": "最佳拍檔"}
PERIODS = {"month": "本月", "all": "累積"}
RULES = "至少兩個人在同一個語音頻道才計時，拒聽和 AFK 頻道不算"


def duration(minutes):
    hours, minutes = divmod(minutes, 60)
    return f"{hours:,} 小時 {minutes} 分" if hours else f"{minutes} 分"


def active_groups(guild):
    """這個伺服器現在要計時的人，每個語音頻道一組：[[user_id, ...], ...]。"""
    groups = []
    for channel in guild.voice_channels:
        if channel == guild.afk_channel:
            continue
        users = [m.id for m in channel.members
                 if not m.bot and m.voice and not (m.voice.self_deaf or m.voice.deaf)]
        if len(users) >= 2:
            groups.append(users)
    return groups


class RankButton(discord.ui.DynamicItem[discord.ui.Button],
                 template=r"voicerank:(?P<kind>time|pair):(?P<period>month|all)"):
    """切換排行榜；bot 重啟後仍可使用。"""
    def __init__(self, kind, period, label="", active=False):
        super().__init__(discord.ui.Button(
            label=label, custom_id=f"voicerank:{kind}:{period}", disabled=active,
            style=discord.ButtonStyle.primary if active else discord.ButtonStyle.secondary))
        self.kind, self.period = kind, period

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(match["kind"], match["period"])

    async def callback(self, interaction):
        embed, view = interaction.client.get_cog("VoiceCog").rank_page(interaction.guild_id, self.kind, self.period)
        await interaction.response.edit_message(embed=embed, view=view)


class OptOutView(discord.ui.View):
    """確認要停止記錄並刪除舊資料。"""
    def __init__(self, db):
        super().__init__(timeout=120)
        self.db = db

    @discord.ui.button(label="停止記錄並刪除我的資料", emoji="🗑️", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.db.opt_out(interaction.guild_id, interaction.user.id)
        await interaction.response.edit_message(
            content="🔕 已停止記錄，你在這個伺服器的語音紀錄也刪除了。想恢復時再用一次 `/語音隱私`。", view=None)


class OptInView(discord.ui.View):
    def __init__(self, db):
        super().__init__(timeout=120)
        self.db = db

    @discord.ui.button(label="重新開始記錄", emoji="🎙️", style=discord.ButtonStyle.success)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.db.opt_in(interaction.guild_id, interaction.user.id)
        await interaction.response.edit_message(content="🎙️ 已重新開始記錄，從 0 開始累積。", view=None)


class VoiceCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.db = VoiceDB()

    async def cog_load(self):
        self.bot.add_dynamic_items(RankButton)
        self.tick_loop.start()

    async def cog_unload(self):
        self.tick_loop.cancel()
        self.bot.remove_dynamic_items(RankButton)

    @tasks.loop(minutes=1)
    async def tick_loop(self):
        try:
            groups = [(guild.id, users) for guild in self.bot.guilds for users in active_groups(guild)]
            if groups:
                self.db.add_minute(groups, int(time.time()))
        except Exception:
            traceback.print_exc()  # 少算一分鐘沒關係，不讓迴圈停掉

    @tick_loop.before_loop
    async def _before_tick(self):
        await self.bot.wait_until_ready()

    def rank_page(self, guild_id, kind, period):
        month = month_key(time.time()) if period == "month" else None
        if kind == "time":
            rows = [(f"<@{r['user_id']}>", r["minutes"]) for r in self.db.top_time(guild_id, month, RANK_SIZE)]
        else:
            rows = [(f"<@{r['user_a']}> × <@{r['user_b']}>", r["minutes"])
                    for r in self.db.top_pairs(guild_id, month, RANK_SIZE)]
        lines = [f"{MEDALS.get(i, f'`{i}.`')} {who}　**{duration(m)}**" for i, (who, m) in enumerate(rows, 1)]
        embed = discord.Embed(title=f"🎙️ 語音陪伴榜｜{PERIODS[period]}{KINDS[kind]}",
                              description="\n".join(lines) or "還沒有紀錄，找朋友一起掛語音吧！",
                              color=discord.Color.gold())
        embed.set_footer(text=f"{RULES}\n不想被記錄可以用 /語音隱私")
        view = discord.ui.View(timeout=None)
        for k, k_name in KINDS.items():
            for p, p_name in PERIODS.items():
                view.add_item(RankButton(k, p, p_name + k_name, active=(k, p) == (kind, period)))
        return embed, view

    @app_commands.command(name="語音排行", description="看誰掛語音最久、誰跟誰最常一起")
    @app_commands.guild_only()
    async def leaderboard(self, interaction: discord.Interaction):
        embed, view = self.rank_page(interaction.guild_id, "time", "month")
        await interaction.response.send_message(embed=embed, view=view)

    @app_commands.command(name="語音紀錄", description="查看掛語音的時數和最常一起的人")
    @app_commands.guild_only()
    @app_commands.rename(member="成員")
    @app_commands.describe(member="要查看誰；不填就是自己")
    async def record(self, interaction: discord.Interaction, member: discord.Member | None = None):
        member = member or interaction.user
        total = self.db.minutes(interaction.guild_id, member.id)
        if not total:
            return await interaction.response.send_message(
                f"🎙️ {member.display_name} 還沒有語音紀錄。{RULES}。", ephemeral=True)
        embed = discord.Embed(title="🎙️ 語音紀錄", color=discord.Color.blurple())
        embed.set_author(name=member.display_name, icon_url=member.display_avatar.url)
        embed.add_field(name="本月", value=duration(
            self.db.minutes(interaction.guild_id, member.id, month_key(time.time()))))
        embed.add_field(name="累積", value=duration(total))
        partners = self.db.partners(interaction.guild_id, member.id, PARTNER_SIZE)
        if partners:
            embed.add_field(name="最常一起的人", inline=False, value="\n".join(
                f"{MEDALS[i]} <@{p['user_id']}>　{duration(p['minutes'])}" for i, p in enumerate(partners, 1)))
        await interaction.response.send_message(embed=embed)

    @app_commands.command(name="語音隱私", description="停止或恢復記錄自己的語音時數")
    @app_commands.guild_only()
    async def privacy(self, interaction: discord.Interaction):
        if self.db.is_optout(interaction.guild_id, interaction.user.id):
            text, view = "🔕 目前**沒有**記錄你的語音時數。", OptInView(self.db)
        else:
            text, view = ("🎙️ 目前**有**記錄你在這個伺服器的語音時數、時段，以及和誰一起。不會記錄說了什麼。\n"
                          "停止後會刪除你的舊紀錄，無法復原。"), OptOutView(self.db)
        await interaction.response.send_message(text, view=view, ephemeral=True)


async def setup(bot):
    await bot.add_cog(VoiceCog(bot))
