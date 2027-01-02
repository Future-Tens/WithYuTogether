"""阿瓦隆：把發起人所在語音頻道的人拉進同一局，私訊身分，用按鈕選隊、表決、出任務。"""
import asyncio
import time

import discord
from discord import app_commands
from discord.ext import commands

from utils.avalon import (MAX_PLAYERS, MAX_REJECTS, MIN_PLAYERS, ROLES, TEAM_SIZES, WINS, Game, fails_needed,
                          roles_for)
from utils.recap_db import RecapDB

TIMEOUT = 3600  # 一小時沒人按按鈕就結束這一局
COLOR = discord.Color.dark_blue()
STAR = "\\*"  # 前面加反斜線，才不會被 Discord 當成斜體


def mentions(user_ids, sep="、"):
    return sep.join(f"<@{u}>" for u in user_ids)


def role_label(role):
    name, good, _ = ROLES[role]
    return f"{'🔵' if good else '🔴'} {name}"


def secret_text(game, user_id):
    """只給本人看的身分和資訊。"""
    role = game.roles[user_id]
    _, good, ability = ROLES[role]
    text = f"{role_label(role)}（{'好人' if good else '壞人'}）\n{ability}"
    hint = {"merlin": "你看到的壞人", "percival": "梅林和莫甘娜是這兩人"}.get(role, "你的壞人同伴")
    if known := game.known(user_id):
        text += f"\n👁️ {hint}：**{'、'.join(discord.utils.escape_markdown(game.players[u]) for u in known)}**"
    return text


def rules_embed():
    embed = discord.Embed(
        title="📖 阿瓦隆規則", color=COLOR,
        description=f"{MIN_PLAYERS}～{MAX_PLAYERS} 人，分成好人和壞人。好人要完成 {WINS} 次任務，壞人要破壞 {WINS} 次任務。")
    embed.add_field(name="怎麼進行", inline=False, value=(
        "1. **選隊**：隊長挑出要出任務的人，大家先討論再送出。\n"
        "2. **表決**：所有人投贊成或反對，過半贊成才通過，投完會公開誰投什麼。沒過就換下一個隊長。\n"
        "3. **出任務**：隊員各自交出成功或失敗。好人只能交成功，壞人兩種都可以。只公布有幾張失敗，不說是誰。\n"
        "4. 換下一個隊長，重複到其中一方拿到 3 次任務。"))
    embed.add_field(name="怎麼獲勝", inline=False, value=(
        f"🔵 **好人**：完成 {WINS} 次任務，而且梅林沒有被刺中。\n"
        f"🔴 **壞人**：破壞 {WINS} 次任務，或連續 {MAX_REJECTS} 次表決沒過，或最後由刺客刺中梅林。"))
    embed.add_field(name="角色", inline=False, value="\n".join(
        f"{role_label(r)}：{text}" for r, text in (
            ("merlin", "知道壞人是誰，但看不到莫德雷德"),
            ("percival", "看得到梅林和莫甘娜，但分不出誰是誰"),
            ("loyal", "沒有額外資訊"),
            ("assassin", f"好人完成 {WINS} 次任務後，可以刺殺一個人"),
            ("morgana", "派西維爾會把他和梅林搞混"),
            ("mordred", "梅林看不到他"),
            ("oberon", "和其他壞人互相不知道身分"))) + "\n除了奧伯倫，壞人一開始就知道彼此是誰。")
    rows = []
    for n, sizes in TEAM_SIZES.items():
        team = "、".join(f"{s}{STAR if fails_needed(n, q) > 1 else ''}" for q, s in enumerate(sizes))
        evil = [ROLES[r][0] for r in roles_for(n) if not ROLES[r][1]]
        rows.append(f"**{n} 人**：好人 {n - len(evil)}、壞人 {len(evil)}（{'、'.join(evil)}）\n　任務人數 {team}")
    embed.add_field(name="人數和配置", inline=False,
                    value="\n".join(rows) + "\n\\* 這次任務要有 2 張失敗才算失敗")
    embed.set_footer(text="討論時可以說謊，但不要把機器人給的身分畫面拿給別人看")
    return embed


class GameView(discord.ui.View):
    """一局遊戲每個階段的按鈕。換階段時會換成新的 View，舊的就失效。"""

    def __init__(self, cog, channel, game, result):
        # 各階段的按鈕排在不同列，因為 discord.py 會先全部放進來檢查寬度，再由下面拿掉用不到的
        super().__init__(timeout=TIMEOUT)
        self.cog, self.channel, self.game = cog, channel, game
        self.result = result  # 上一個階段的結果，更新畫面時要留著
        self.message = None  # 這組按鈕所在的訊息
        groups = {"team": (self.pick_team, self.propose), "vote": (self.approve, self.reject),
                  "quest": (self.success, self.fail), "assassin": (self.pick_target, self.stab)}
        for phase, items in groups.items():
            if phase != game.phase:
                for item in items:
                    self.remove_item(item)
        self.target = None  # 刺客目前選的人
        if game.phase == "team":
            self.pick_team.options = self._options(game.seats)
            self.pick_team.min_values = self.pick_team.max_values = game.team_size
            self.pick_team.placeholder = f"隊長選 {game.team_size} 個人出任務"
            self.propose.disabled = not game.team
        elif game.phase == "assassin":
            self.pick_target.options = self._options([u for u in game.seats if game.is_good(u)])

    def _options(self, user_ids):
        return [discord.SelectOption(label=self.game.players[u][:100], value=str(u), default=u in self.game.team)
                for u in user_ids]

    async def on_timeout(self):
        self.cog.finish(self.channel.id, self.game)

    async def interaction_check(self, interaction):
        if self.cog.games.get(self.channel.id) is not self.game or self.is_finished():
            await interaction.response.send_message("⌛ 這一局已經結束，或已經進入下一個階段。", ephemeral=True)
            return False
        return True

    async def _only(self, interaction, user_ids, text):
        if interaction.user.id in user_ids:
            return True
        await interaction.response.send_message(text, ephemeral=True)
        return False

    async def _next(self, interaction, result):
        """收掉目前的按鈕，另外發一則新訊息進入下一個階段。"""
        self.stop()
        if self.game.phase == "over":
            self.cog.finish(self.channel.id, self.game)
            self.cog.record(self.channel.guild.id, self.game)
        await interaction.response.edit_message(view=None)
        await self.cog.show(interaction, self.channel, self.game, result)

    # ---------- 選隊 ----------

    @discord.ui.select(placeholder="選擇隊員", row=0)
    async def pick_team(self, interaction: discord.Interaction, select: discord.ui.Select):
        if await self._only(interaction, [self.game.leader], "👑 只有隊長可以選隊員。"):
            self.game.pick(int(v) for v in select.values)
            select.options = self._options(self.game.seats)
            self.propose.disabled = False
            await interaction.response.edit_message(embed=self.cog.embed(self.game, self.result), view=self)

    @discord.ui.button(label="送出表決", emoji="🗳️", style=discord.ButtonStyle.primary, row=2)
    async def propose(self, interaction: discord.Interaction, button: discord.ui.Button):
        if await self._only(interaction, [self.game.leader], "👑 只有隊長可以送出。"):
            self.game.propose()
            await self._next(interaction, None)

    # ---------- 表決 ----------

    async def _vote(self, interaction, approve):
        game = self.game
        if not await self._only(interaction, game.seats, "👀 你不在這一局裡。"):
            return
        if not game.vote(interaction.user.id, approve):
            await interaction.response.edit_message(embed=self.cog.embed(game, self.result))
            return await interaction.followup.send(
                f"你投了{'👍 **贊成**' if approve else '👎 **反對**'}，全部投完前可以改。", ephemeral=True)
        votes, team = game.votes, game.team
        passed = game.settle_vote()
        result = (f"🗳️ 隊伍 {mentions(team)} 表決**{'通過' if passed else '沒過'}**\n"
                  + "\n".join(f"{icon} {len(who)}：{mentions(who) or '沒有人'}" for icon, who in (
                      ("👍 贊成", [u for u in game.seats if votes[u]]),
                      ("👎 反對", [u for u in game.seats if not votes[u]]))))
        await self._next(interaction, result)

    @discord.ui.button(label="贊成", emoji="👍", style=discord.ButtonStyle.success, row=2)
    async def approve(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._vote(interaction, True)

    @discord.ui.button(label="反對", emoji="👎", style=discord.ButtonStyle.danger, row=2)
    async def reject(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._vote(interaction, False)

    # ---------- 出任務 ----------

    async def _play(self, interaction, success):
        game, user = self.game, interaction.user.id
        if not await self._only(interaction, game.team, "👀 你沒有參加這次任務。"):
            return
        if not success and game.is_good(user):
            return await interaction.response.send_message("🔵 好人只能交出「成功」，請改按成功。", ephemeral=True)
        if not game.play(user, success):
            await interaction.response.edit_message(embed=self.cog.embed(game, self.result))
            return await interaction.followup.send(
                f"你交出了**{'成功' if success else '失敗'}**，全部交出前可以改。", ephemeral=True)
        number, team = game.quest + 1, game.team
        won, fails = game.settle_quest()
        await self._next(interaction, f"{'🔵' if won else '🔴'} 第 {number} 次任務**{'成功' if won else '失敗'}**"
                                      f"，有 **{fails}** 張失敗\n隊員：{mentions(team)}")

    @discord.ui.button(label="成功", emoji="✅", style=discord.ButtonStyle.secondary, row=3)
    async def success(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._play(interaction, True)

    @discord.ui.button(label="失敗", emoji="💥", style=discord.ButtonStyle.secondary, row=3)
    async def fail(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._play(interaction, False)

    # ---------- 刺殺 ----------

    @discord.ui.select(placeholder="刺客選擇要刺殺的人", row=1)
    async def pick_target(self, interaction: discord.Interaction, select: discord.ui.Select):
        if await self._only(interaction, self.game.who("assassin"), "🗡️ 只有刺客可以選。"):
            self.target = int(select.values[0])
            for option in select.options:
                option.default = option.value == select.values[0]
            self.stab.disabled = False
            await interaction.response.edit_message(view=self)

    @discord.ui.button(label="確定刺殺", emoji="🗡️", style=discord.ButtonStyle.danger, row=3, disabled=True)
    async def stab(self, interaction: discord.Interaction, button: discord.ui.Button):
        if await self._only(interaction, self.game.who("assassin"), "🗡️ 只有刺客可以刺殺。"):
            self.game.assassinate(self.target)
            await self._next(interaction, f"🗡️ 刺客刺殺了 <@{self.target}>，他是 **{role_label(self.game.roles[self.target])}**")

    # ---------- 每個階段都有 ----------

    @discord.ui.button(label="看我的身分", emoji="🔍", style=discord.ButtonStyle.secondary, row=4)
    async def secret(self, interaction: discord.Interaction, button: discord.ui.Button):
        if await self._only(interaction, self.game.seats, "👀 你不在這一局裡。"):
            await interaction.response.send_message(f"🤫 {secret_text(self.game, interaction.user.id)}", ephemeral=True)

    @discord.ui.button(label="規則", emoji="📖", style=discord.ButtonStyle.secondary, row=4)
    async def rules(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_message(embed=rules_embed(), ephemeral=True)

    @discord.ui.button(label="結束遊戲", emoji="🛑", style=discord.ButtonStyle.secondary, row=4)
    async def stop_game(self, interaction: discord.Interaction, button: discord.ui.Button):
        """主持人和管理員可以結束；主持人離開語音頻道後，任何玩家都可以。"""
        host, user = self.game.host_id, interaction.user.id
        host_left = host not in [m.id for m in self.channel.members]
        if not (user == host or interaction.permissions.manage_messages or host_left and user in self.game.players):
            return await interaction.response.send_message(f"❌ 只有主持人 <@{host}> 可以結束遊戲。", ephemeral=True)
        await interaction.response.send_message("確定要結束這一局嗎？會公開所有人的身分。",
                                                view=StopView(self.cog, self.channel, self.game), ephemeral=True)


class StopView(discord.ui.View):
    def __init__(self, cog, channel, game):
        super().__init__(timeout=300)
        self.cog, self.channel, self.game = cog, channel, game

    @discord.ui.button(label="確定結束", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.stop()
        if self.cog.games.get(self.channel.id) is not self.game:
            return await interaction.response.edit_message(content="⌛ 這一局已經結束了。", view=None)
        await self.cog.close_view(self.channel.id)
        self.cog.finish(self.channel.id, self.game)
        self.game.phase = "over"
        await interaction.response.edit_message(content="🛑 已結束。", view=None)
        await self.cog.show(interaction, self.channel, self.game, None)


class AvalonCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.recap = RecapDB()
        self.games = {}  # 語音頻道 id → 進行中的 Game
        self.views = {}  # 語音頻道 id → 目前有效的 GameView

    def finish(self, channel_id, game):
        if self.games.get(channel_id) is game:
            del self.games[channel_id]
            self.views.pop(channel_id, None)

    def record(self, guild_id, game):
        """記下戰績；提前結束的局不記。"""
        players = [(u, game.roles[u], game.is_good(u) == (game.winner == "good"), None) for u in game.seats]
        self.recap.add_match(guild_id, "avalon", game.winner, game.reason, players, int(time.time()))

    async def close_view(self, channel_id):
        """讓目前的按鈕失效，並從訊息上拿掉。"""
        view = self.views.pop(channel_id, None)
        if view is None:
            return
        view.stop()
        if view.message:
            try:
                await view.message.edit(view=None)
            except discord.HTTPException:
                pass

    async def show(self, interaction, channel, game, result):
        """發出目前階段的訊息。interaction 要已經回應過。"""
        if game.phase == "over":
            return await interaction.followup.send(embed=self.end_embed(game, result))
        view = GameView(self, channel, game, result)
        self.views[channel.id] = view
        ping = {"team": [game.leader], "quest": game.team, "assassin": game.who("assassin")}.get(game.phase, [])
        message = await interaction.followup.send(mentions(ping, " ") or None, embed=self.embed(game, result),
                                                  view=view, wait=True)
        # followup 的訊息 15 分鐘後就不能再用原本的方式編輯，所以改用頻道的
        view.message = interaction.channel.get_partial_message(message.id)

    # ---------- 畫面 ----------

    def board(self, game):
        """任務進度：每次任務的人數和結果。"""
        cells = []
        for q, size in enumerate(TEAM_SIZES[len(game.seats)]):
            icon = ("🔵" if game.results[q] else "🔴") if q < len(game.results) else "▶️" if q == game.quest and game.phase != "assassin" else "⚪"
            cells.append(f"{icon} {size} 人{STAR if fails_needed(len(game.seats), q) > 1 else ''}")
        return "　".join(cells)

    def embed(self, game, result=None):
        # 第 5 次任務打完才刺殺時已經沒有「這次任務」，所以刺殺要先分開處理
        if game.phase == "assassin":
            title = "🗡️ 刺殺梅林"
            text = (f"好人完成了 {WINS} 次任務！壞人現在公開身分，討論後由刺客 "
                    f"{mentions(game.who('assassin'))} 選一個人刺殺。")
        else:
            title, text = {
                "team": ("👑 隊長選隊", f"隊長 <@{game.leader}> 從選單選 **{game.team_size}** 個人，大家討論後按「送出表決」。"),
                "vote": ("🗳️ 表決隊伍", "所有人投贊成或反對，過半贊成才通過。投完會公開誰投什麼。"),
                "quest": ("⚔️ 出任務", "隊員按「成功」或「失敗」，別人看不到你按了什麼。好人只能交成功。"),
            }[game.phase]
            title = f"第 {game.quest + 1} 次任務｜{title}"
        embed = discord.Embed(title=title, color=COLOR, description=f"{result}\n\n{text}" if result else text)
        embed.add_field(name="任務進度", value=self.board(game), inline=False)
        if game.phase == "assassin":
            embed.add_field(name="壞人", value="\n".join(f"<@{u}>　{role_label(game.roles[u])}" for u in game.evils()))
            return embed
        if game.phase != "quest":
            embed.add_field(name="連續沒過", inline=False, value=(
                f"{game.rejects} / {MAX_REJECTS}" + ("　⚠️ 這次再沒過，壞人直接獲勝" if game.rejects == MAX_REJECTS - 1 else "")))
        if game.fails_needed > 1:
            embed.add_field(name="特別規則", value=f"這次任務要有 {game.fails_needed} 張失敗才算失敗", inline=False)
        if game.team:
            embed.add_field(name=f"隊伍 {len(game.team)} 人", value=mentions(game.team), inline=False)
        if game.phase == "team":
            embed.add_field(name="隊長順序", inline=False, value="\n".join(
                f"{i}. <@{u}>{' 👑' if u == game.leader else ''}" for i, u in enumerate(game.seats, 1)))
        elif waiting := game.waiting():
            total = len(game.seats) if game.phase == "vote" else len(game.team)
            embed.add_field(name=f"已完成 {total - len(waiting)} / {total}", value=f"還在等：{mentions(waiting)}", inline=False)
        embed.set_footer(text=f"主持人：{game.players[game.host_id]}　訊息被洗掉了？再輸入一次 /阿瓦隆")
        return embed

    def end_embed(self, game, result):
        title = {"good": "🔵 好人獲勝！", "evil": "🔴 壞人獲勝！"}.get(game.winner, "🛑 遊戲提前結束")
        text = "\n\n".join(t for t in (result, game.reason) if t)
        embed = discord.Embed(title=title, description=text or None, color=discord.Color.gold())
        embed.add_field(name="任務結果", inline=False,
                        value="".join("🔵" if r else "🔴" for r in game.results) or "還沒有出過任務")
        embed.add_field(name="所有人的身分", inline=False, value="\n".join(
            f"{role_label(r)}　{mentions(game.who(r))}" for r in ROLES if game.who(r)))
        embed.set_footer(text="再玩一局：/阿瓦隆")
        return embed

    # ---------- 指令 ----------

    @app_commands.command(name="阿瓦隆說明", description="查看阿瓦隆的規則、角色和人數配置")
    async def show_rules(self, interaction: discord.Interaction):
        await interaction.response.send_message(embed=rules_embed())

    @app_commands.command(name="阿瓦隆", description=f"和你所在語音頻道的人玩一局阿瓦隆（{MIN_PLAYERS}～{MAX_PLAYERS} 人）")
    @app_commands.guild_only()
    async def start(self, interaction: discord.Interaction):
        reject = lambda text: interaction.response.send_message(text, ephemeral=True)
        voice = interaction.user.voice
        if voice is None or voice.channel is None:
            return await reject("❌ 你要先進入語音頻道，才能開始遊戲。規則請看 `/阿瓦隆說明`。")
        channel = voice.channel
        if game := self.games.get(channel.id):
            if interaction.user.id not in game.players:
                return await reject(f"⏳ {channel.mention} 已經有一局在進行了。")
            if channel.id not in self.views:
                return await reject("⏳ 正在準備下一個階段，請等幾秒再試。")
            # 重新貼出目前的畫面
            await interaction.response.defer()
            result = self.views[channel.id].result
            await self.close_view(channel.id)
            return await self.show(interaction, channel, game, result)
        members = [m for m in channel.members if not m.bot]
        if not MIN_PLAYERS <= len(members) <= MAX_PLAYERS:
            return await reject(f"❌ 阿瓦隆要 {MIN_PLAYERS}～{MAX_PLAYERS} 個人，{channel.mention} 現在有 {len(members)} 個人。")

        game = Game(interaction.user.id, {m.id: m.display_name for m in members})
        self.games[channel.id] = game  # 先佔住，避免私訊還沒發完又開一局
        try:
            await interaction.response.defer()
            sent = await asyncio.gather(*(self._send_secret(m, game, interaction.guild) for m in members))
            failed = [m.id for m, ok in zip(members, sent) if not ok]
            text = f"📨 已經把身分私訊給 {channel.mention} 的 {len(members)} 個人，遊戲開始！"
            if failed:
                text += f"\n⚠️ {mentions(failed)} 沒有開放私訊，請按下面的「看我的身分」。"
            await self.show(interaction, channel, game, text)
        except BaseException:
            self.finish(channel.id, game)
            raise

    @staticmethod
    async def _send_secret(member, game, guild):
        """私訊這個人的身分，回傳有沒有成功。"""
        try:
            await member.send(f"🏰 **阿瓦隆**（{guild.name}）\n{secret_text(game, member.id)}")
            return True
        except discord.HTTPException:
            return False


async def setup(bot):
    await bot.add_cog(AvalonCog(bot))
