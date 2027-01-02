"""誰是臥底：把發起人所在語音頻道的人拉進同一局，私訊每個人的詞，用按鈕投票。"""
import asyncio
import json
import random
import time
from collections import deque

import discord
from discord import app_commands
from discord.ext import commands

from utils.recap_db import RecapDB
from utils.undercover import MAX_PLAYERS, MIN_PLAYERS, Game, default_undercovers

WORDS_PATH = "data/undercover_words.json"
TIMEOUT = 3600  # 一小時沒人按按鈕就結束這一局
RECENT = 30     # 每個伺服器最近用過的題目不重複
COLOR = discord.Color.dark_purple()


def mentions(user_ids, sep="、"):
    return sep.join(f"<@{u}>" for u in user_ids)


class GameView(discord.ui.View):
    """一局遊戲每個階段的按鈕。換階段時會換成新的 View，舊的就失效。"""

    def __init__(self, cog, channel, game):
        super().__init__(timeout=TIMEOUT)
        self.cog, self.channel, self.game = cog, channel, game
        if game.voting:
            self.remove_item(self.start_vote)
            self.pick.options = [discord.SelectOption(label=game.players[u][:100], value=str(u)) for u in game.alive]
        else:
            self.remove_item(self.pick)
            self.remove_item(self.settle)

    async def on_timeout(self):
        self.cog.finish(self.channel.id, self.game)

    async def interaction_check(self, interaction):
        if self.cog.games.get(self.channel.id) is not self.game or self.is_finished():
            await interaction.response.send_message("⌛ 這一局已經結束了。", ephemeral=True)
            return False
        if interaction.user.id not in self.game.players and not interaction.permissions.manage_messages:
            await interaction.response.send_message("👀 你不在這一局裡。", ephemeral=True)
            return False
        return True

    async def _can_manage(self, interaction):
        """主持人和管理員可以控制流程；主持人離開語音頻道後，任何玩家都可以。"""
        host = self.game.host_id
        if (interaction.user.id == host or interaction.permissions.manage_messages
                or host not in [m.id for m in self.channel.members]):
            return True
        await interaction.response.send_message(f"❌ 只有主持人 <@{host}> 可以按。", ephemeral=True)
        return False

    async def _next(self, interaction, embed, over=False):
        """收掉目前的按鈕，另外發一則新訊息進入下一個階段。"""
        self.stop()
        view = None if over else GameView(self.cog, self.channel, self.game)
        await interaction.response.edit_message(view=None)
        await interaction.followup.send(embed=embed, **({"view": view} if view else {}))

    @discord.ui.select(placeholder="你覺得誰是臥底？（可以改投）", row=0)
    async def pick(self, interaction: discord.Interaction, select: discord.ui.Select):
        game, voter, target = self.game, interaction.user.id, int(select.values[0])
        if voter not in game.alive:
            return await interaction.response.send_message("👻 你已經出局，不能投票。", ephemeral=True)
        if voter == target:
            return await interaction.response.send_message("❌ 不能投給自己。", ephemeral=True)
        if game.vote(voter, target):
            return await self._settle(interaction)
        await interaction.response.edit_message(embed=self.cog.vote_embed(game))

    @discord.ui.button(label="看我的詞", emoji="🔍", style=discord.ButtonStyle.secondary, row=1)
    async def my_word(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id not in self.game.players:
            return await interaction.response.send_message("👀 你不在這一局裡。", ephemeral=True)
        await interaction.response.send_message(
            f"🤫 你的詞是：**{self.game.word_of(interaction.user.id)}**", ephemeral=True)

    @discord.ui.button(label="開始投票", emoji="🗳️", style=discord.ButtonStyle.primary, row=1)
    async def start_vote(self, interaction: discord.Interaction, button: discord.ui.Button):
        if await self._can_manage(interaction):
            self.game.start_vote()
            await self._next(interaction, self.cog.vote_embed(self.game))

    @discord.ui.button(label="直接結算", emoji="⏩", style=discord.ButtonStyle.primary, row=1)
    async def settle(self, interaction: discord.Interaction, button: discord.ui.Button):
        if await self._can_manage(interaction):
            await self._settle(interaction)

    @discord.ui.button(label="結束遊戲", emoji="🛑", style=discord.ButtonStyle.danger, row=1)
    async def stop_game(self, interaction: discord.Interaction, button: discord.ui.Button):
        if await self._can_manage(interaction):
            self.cog.finish(self.channel.id, self.game)
            await self._next(interaction, self.cog.end_embed(self.game, "🛑 遊戲提前結束"), over=True)

    async def _settle(self, interaction):
        game = self.game
        out, counts = game.settle()
        result = "\n".join(f"<@{u}>　{n} 票" for u, n in counts.most_common()) or "沒有人投票"
        if out is None:
            result += "\n\n🤝 沒有人出局（平手或沒人投票）。"
        else:
            role = "🕵️ 臥底" if out in game.undercovers else "👤 平民"
            result += f"\n\n💀 <@{out}> 出局，身分是 **{role}**！"
        winner = game.winner()
        if winner:
            if winner == "undercover" and game.settled >= game.max_rounds:
                result += f"\n\n⌛ {game.max_rounds} 輪投票結束，還有臥底沒被抓到。"
            self.cog.finish(self.channel.id, game)
            self.cog.record(self.channel.guild.id, game, winner)
            title = "🎉 平民獲勝！" if winner == "civilian" else "🕵️ 臥底獲勝！"
            return await self._next(interaction, self.cog.end_embed(game, title, result), over=True)
        game.next_round()
        await self._next(interaction, self.cog.round_embed(game, result))


class UndercoverCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        with open(WORDS_PATH, "r", encoding="utf-8") as f:
            self.words = json.load(f)
        self.recap = RecapDB()
        self.games = {}   # 語音頻道 id → 進行中的 Game
        self.recent = {}  # 伺服器 id → 最近用過的題目編號

    def finish(self, channel_id, game):
        if self.games.get(channel_id) is game:
            del self.games[channel_id]

    def record(self, guild_id, game, winner):
        """記下戰績；提前結束的局不記。"""
        players = []
        for u in game.players:
            role = "undercover" if u in game.undercovers else "civilian"
            players.append((u, role, role == winner, u in game.alive))
        self.recap.add_match(guild_id, "undercover", winner, f"{game.word} / {game.undercover_word}",
                             players, int(time.time()))

    def _pick_words(self, guild_id):
        recent = self.recent.setdefault(guild_id, deque(maxlen=min(RECENT, len(self.words) - 1)))
        i = random.choice([i for i in range(len(self.words)) if i not in recent])
        recent.append(i)
        return self.words[i]

    # ---------- 畫面 ----------

    def round_embed(self, game, result=None):
        embed = discord.Embed(title=f"🕵️ 誰是臥底｜第 {game.round} / {game.max_rounds} 輪", description=result, color=COLOR)
        embed.add_field(name="發言順序", inline=False,
                        value="\n".join(f"{i}. <@{u}>" for i, u in enumerate(game.alive, 1)))
        bad = len(game.undercovers & set(game.alive))
        embed.add_field(name="怎麼玩", inline=False, value=(
            f"場上有 **{bad}** 個臥底，他的詞和大家很像但不一樣，而且他自己也不知道。\n"
            "照順序用一句話描述自己的詞，不要直接說出來。都說完後由主持人按「開始投票」。\n"
            f"{game.max_rounds} 輪投票內沒抓出所有臥底，就是臥底獲勝。"))
        embed.set_footer(text=f"主持人：{game.players[game.host_id]}")
        return embed

    def vote_embed(self, game):
        embed = discord.Embed(title=f"🗳️ 第 {game.round} / {game.max_rounds} 輪投票", color=COLOR,
                              description="從選單選出你覺得是臥底的人，全部投完會自動公布。")
        embed.add_field(name=f"已投票 {len(game.votes)} / {len(game.alive)}",
                        value=f"還在等：{mentions(game.waiting())}")
        return embed

    def end_embed(self, game, title, result=None):
        embed = discord.Embed(title=title, description=result, color=discord.Color.gold())
        embed.add_field(name="平民的詞", value=f"**{game.word}**")
        embed.add_field(name="臥底的詞", value=f"**{game.undercover_word}**")
        embed.add_field(name="臥底", value=mentions(game.undercovers), inline=False)
        embed.set_footer(text="再玩一局：/誰是臥底")
        return embed

    # ---------- 開局 ----------

    @app_commands.command(name="誰是臥底", description="和你所在語音頻道的人玩一局誰是臥底")
    @app_commands.guild_only()
    @app_commands.rename(undercovers="臥底人數")
    @app_commands.describe(undercovers="不填會依人數自動決定")
    async def start(self, interaction: discord.Interaction,
                    undercovers: app_commands.Range[int, 1, 5] | None = None):
        reject = lambda text: interaction.response.send_message(text, ephemeral=True)
        voice = interaction.user.voice
        if voice is None or voice.channel is None:
            return await reject("❌ 你要先進入語音頻道，才能開始遊戲。")
        channel = voice.channel
        if channel.id in self.games:
            return await reject(f"⏳ {channel.mention} 已經有一局在進行了，請先結束那一局。")
        members = [m for m in channel.members if not m.bot]
        if len(members) < MIN_PLAYERS:
            return await reject(f"❌ 至少要 {MIN_PLAYERS} 個人，{channel.mention} 現在只有 {len(members)} 個人。")
        if len(members) > MAX_PLAYERS:
            return await reject(f"❌ 最多 {MAX_PLAYERS} 個人，{channel.mention} 現在有 {len(members)} 個人。")
        undercovers = undercovers or default_undercovers(len(members))
        if 2 * undercovers >= len(members):
            return await reject(f"❌ {len(members)} 個人最多只能有 {(len(members) - 1) // 2} 個臥底。")

        game = Game(interaction.user.id, {m.id: m.display_name for m in members},
                    self._pick_words(interaction.guild_id), undercovers)
        self.games[channel.id] = game  # 先佔住，避免私訊還沒發完又開一局
        try:
            await interaction.response.defer()
            sent = await asyncio.gather(*(self._send_word(m, game, interaction.guild) for m in members))
            failed = [m.id for m, ok in zip(members, sent) if not ok]
            text = f"📨 已經把詞私訊給 {channel.mention} 的 {len(members)} 個人，遊戲開始！"
            if failed:
                text += f"\n⚠️ {mentions(failed)} 沒有開放私訊，請按下面的「看我的詞」。"
            await interaction.followup.send(text, embed=self.round_embed(game), view=GameView(self, channel, game))
        except BaseException:
            self.finish(channel.id, game)
            raise

    @staticmethod
    async def _send_word(member, game, guild):
        """私訊這個人的詞，回傳有沒有成功。"""
        try:
            await member.send(f"🕵️ **誰是臥底**（{guild.name}）\n你的詞是：**{game.word_of(member.id)}**\n"
                              "輪到你時用一句話描述它，不要直接說出來。你也可能就是臥底！")
            return True
        except discord.HTTPException:
            return False


async def setup(bot):
    await bot.add_cog(UndercoverCog(bot))
