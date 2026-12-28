"""活躍系統的指令：/活躍、/活躍獎品 新增｜刪除｜查看、/活躍紀錄。
只註冊在 config.json 的 activity_guild_id 列的伺服器（可以填一個或陣列）；活躍畫面本身由 TownCog 繪製（按鈕走小鎮那套 DynamicItem）。"""
import time
import traceback

import discord
from discord import app_commands
from discord.ext import commands

from cogs.town_cog import NO_PINGS, PURPLE, load_activity_guilds
from utils.town_service import TownError, activity_open

ADMIN = discord.Permissions(manage_guild=True)


class ActivityCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.guild_ids = load_activity_guilds()
        self._commands = []

    @property
    def town(self):
        return self.bot.get_cog("TownCog")

    # ---------- 註冊：只加在活躍伺服器 ----------

    async def cog_load(self):
        if not self.guild_ids:
            print("ℹ️ config.json 沒有 activity_guild_id，活躍系統關閉")
            return
        tree = self.bot.tree

        @app_commands.command(name="活躍", description="查看活躍點數、兌換楓之谷虛寶")
        @app_commands.guild_only()
        async def activity(interaction: discord.Interaction):
            await self.open_activity(interaction)

        prizes = app_commands.Group(name="活躍獎品", description="管理活躍兌換的獎品（管理員）",
                                    guild_only=True, default_permissions=ADMIN)

        @prizes.command(name="新增", description="新增一個每月補貨的兌換獎品")
        @app_commands.rename(name="名稱", monthly_qty="每月數量", cost="點數", emoji="emoji")
        @app_commands.describe(name="獎品名稱，例如 皇家美髮券", monthly_qty="每月 1 號補滿的數量",
                               cost="兌換需要的活躍點數", emoji="按鈕上的 emoji，可以用伺服器自訂 emoji（不填就是 🎁）")
        async def add_prize(interaction: discord.Interaction,
                            name: app_commands.Range[str, 1, 30],
                            monthly_qty: app_commands.Range[int, 1, 999],
                            cost: app_commands.Range[int, 1, 100000],
                            emoji: str | None = None):
            await self.add_prize(interaction, name, monthly_qty, cost, emoji)

        @prizes.command(name="刪除", description="刪除一個兌換獎品（還沒發放的紀錄會保留）")
        async def delete_prize(interaction: discord.Interaction):
            await self.delete_prize(interaction)

        @prizes.command(name="查看", description="查看目前設定的兌換獎品（活躍系統準備中也能用）")
        async def list_prizes(interaction: discord.Interaction):
            await self.list_prizes(interaction)

        @app_commands.command(name="活躍紀錄", description="查看還沒發放的虛寶兌換，標成已發放（管理員）")
        @app_commands.guild_only()
        @app_commands.default_permissions(manage_guild=True)
        async def records(interaction: discord.Interaction):
            await self.records(interaction)

        self._commands = [activity, prizes, records]
        for gid in self.guild_ids:
            guild = discord.Object(gid)
            for cmd in self._commands:
                tree.add_command(cmd, guild=guild)
            try:
                await tree.sync(guild=guild)
                print(f"🚀 活躍系統指令已同步到伺服器 {gid}")
            except discord.HTTPException as e:
                print(f"❌ 活躍系統指令同步失敗（bot 在伺服器 {gid} 裡嗎？）: {e}")

    async def cog_unload(self):
        for gid in self.guild_ids:
            for cmd in self._commands:
                self.bot.tree.remove_command(cmd.name, guild=discord.Object(gid))

    # ---------- 共用 ----------

    async def _guard(self, interaction, admin=False):
        """確認是在活躍伺服器、TownCog 有載入；admin=True 時再確認管理伺服器權限。"""
        if interaction.guild_id not in self.guild_ids or self.town is None:
            await interaction.response.send_message("這個伺服器沒有開放活躍系統。", ephemeral=True)
            return False
        if admin and not interaction.permissions.manage_guild:
            await interaction.response.send_message("只有管理員（管理伺服器權限）可以用這個指令。", ephemeral=True)
            return False
        return True

    async def _fail(self, interaction, text):
        if interaction.response.is_done():
            await interaction.followup.send(text, ephemeral=True)
        else:
            await interaction.response.send_message(text, ephemeral=True)

    # ---------- /活躍 ----------

    async def open_activity(self, interaction):
        if not await self._guard(interaction):
            return
        content = self.town.content
        if not content.activity.get("open", True):
            await interaction.response.send_message(
                content.activity.get("closed_text", "活躍系統準備中，敬請期待！"), ephemeral=True)
            return
        now = int(time.time())
        town = self.town
        town.db.ensure_player(interaction.guild_id, interaction.user.id, interaction.user.display_name, now)
        embed, view = town.render("activity", interaction.guild_id, interaction.user.id, now)
        await interaction.response.send_message(embed=embed, view=view, ephemeral=True, allowed_mentions=NO_PINGS)

    # ---------- /活躍獎品 ----------

    def _parse_emoji(self, raw):
        """回傳要存的 emoji 字串；不能用的回傳 None。"""
        raw = raw.strip()
        pe = discord.PartialEmoji.from_str(raw)
        if pe.id is not None:
            return str(pe) if self.bot.get_emoji(pe.id) is not None else None
        # 一般 emoji：不能含英數字，長度也不會太長（擋掉打錯的文字）
        if not raw or len(raw) > 8 or any(c.isascii() and c.isalnum() for c in raw):
            return None
        return raw

    async def add_prize(self, interaction, name, monthly_qty, cost, emoji_raw):
        if not await self._guard(interaction, admin=True):
            return
        emoji = None
        if emoji_raw:
            emoji = self._parse_emoji(emoji_raw)
            if emoji is None:
                await interaction.response.send_message(
                    "這個 emoji 不能用：自訂 emoji 要是 bot 所在伺服器的 emoji，或填一般的 emoji（例如 💇）。", ephemeral=True)
                return
        try:
            self.town.act.add_prize(interaction.guild_id, name.strip(), emoji, monthly_qty, cost, int(time.time()))
        except TownError as e:
            await interaction.response.send_message(str(e), ephemeral=True)
            return
        shown = emoji or self.town.content.activity["default_emoji"]
        when = ("玩家重新整理活躍畫面就會看到。" if activity_open(self.town.content)
                else "活躍系統還在準備中，開放後玩家才會看到。")
        await interaction.response.send_message(
            f"✅ 新增獎品 {shown} **{name.strip()}**：每月 {monthly_qty} 個、{cost} 點。{when}", ephemeral=True)

    async def list_prizes(self, interaction):
        """目前的獎品設定；不檢查活躍系統是否開放，讓管理員可以先設定好。"""
        if not await self._guard(interaction, admin=True):
            return
        content = self.town.content
        prizes = self.town.act.prizes(interaction.guild_id, int(time.time()))
        e = discord.Embed(title=f"🎁 活躍獎品（{len(prizes)}／{content.activity['max_prizes']}）", color=PURPLE)
        status = ("🟢 活躍系統**開放中**，玩家現在就能兌換。" if activity_open(content)
                  else "🟡 活躍系統**準備中**，玩家還看不到這些獎品，可以先設定好。")
        lines = [f"{self.town._prize_emoji_text(p['emoji'])} **{p['name']}** — {p['cost']:,} 點"
                 f" · 每月 {p['monthly_qty']} 個（本月剩 {p['remaining']} 個）" for p in prizes]
        e.description = status + "\n\n" + ("\n".join(lines) or "目前沒有獎品。")
        e.set_footer(text="用 /活躍獎品 新增、/活躍獎品 刪除 調整 · 每月 1 號補滿")
        await interaction.response.send_message(embed=e, ephemeral=True, allowed_mentions=NO_PINGS)

    async def delete_prize(self, interaction):
        if not await self._guard(interaction, admin=True):
            return
        prizes = self.town.act.prizes(interaction.guild_id, int(time.time()))
        if not prizes:
            await interaction.response.send_message("目前沒有獎品。", ephemeral=True)
            return
        view = discord.ui.View(timeout=300)
        select = discord.ui.Select(placeholder="選擇要刪除的獎品", options=[
            discord.SelectOption(label=p["name"], value=str(p["id"]), emoji=self.town._prize_emoji(p["emoji"]),
                                 description=f"{p['cost']} 點 · 每月 {p['monthly_qty']} 個 · 本月剩 {p['remaining']} 個")
            for p in prizes])

        async def chosen(inter: discord.Interaction):
            try:
                p = self.town.act.delete_prize(inter.guild_id, int(select.values[0]), int(time.time()))
            except TownError as e:
                await inter.response.edit_message(content=str(e), view=None)
                return
            await inter.response.edit_message(
                content=f"🗑️ 已刪除 {self.town._prize_emoji_text(p['emoji'])} **{p['name']}**。"
                        "還沒發放的兌換紀錄仍然會出現在 `/活躍紀錄`。", view=None)

        select.callback = chosen
        view.add_item(select)
        await interaction.response.send_message("要刪除哪一個獎品？", view=view, ephemeral=True)

    # ---------- /活躍紀錄 ----------

    def _records_page(self, guild_id, notice=None):
        pending = self.town.act.pending(guild_id)
        total = self.town.act.pending_count(guild_id)
        e = discord.Embed(title=f"📋 待發放的虛寶（{total} 筆）", color=PURPLE)
        if not pending:
            e.description = "沒有待發放的兌換，辛苦了！"
        else:
            lines = [f"`#{r['id']}` <t:{r['created_at']}:f> {self.town._prize_emoji_text(r['emoji'])}**{r['name']}**"
                     f" → 「**{r['character']}**」（<@{r['user_id']}>）" for r in pending]
            e.description = "\n".join(lines)
            if total > len(pending):
                e.description += f"\n…還有 {total - len(pending)} 筆，先發完上面的再看。"
        if notice:
            e.description = f"{notice}\n\n{e.description}"
        e.set_footer(text="從選單選一筆標成已發放，bot 會私訊通知玩家 · 名字是兌換當下的伺服器暱稱")
        view = discord.ui.View(timeout=600)
        if pending:
            select = discord.ui.Select(placeholder="✅ 選一筆標成已發放", options=[
                discord.SelectOption(label=f"#{r['id']} {r['character']}"[:100], value=str(r["id"]),
                                     description=f"{r['name']}"[:100], emoji=self.town._prize_emoji(r["emoji"]))
                for r in pending])

            async def chosen(inter: discord.Interaction):
                await self.deliver(inter, int(select.values[0]))

            select.callback = chosen
            view.add_item(select)
        return e, view

    async def records(self, interaction):
        if not await self._guard(interaction, admin=True):
            return
        e, view = self._records_page(interaction.guild_id)
        await interaction.response.send_message(embed=e, view=view, ephemeral=True, allowed_mentions=NO_PINGS)

    async def deliver(self, interaction, redemption_id):
        try:
            r = self.town.act.deliver(interaction.guild_id, redemption_id, interaction.user.id, int(time.time()))
        except TownError as e:
            e2, view = self._records_page(interaction.guild_id, notice=f"⚠️ {e}")
            await interaction.response.edit_message(embed=e2, view=view, allowed_mentions=NO_PINGS)
            return
        emoji = self.town._prize_emoji_text(r["emoji"])
        notice = f"✅ `#{r['id']}` {emoji}{r['name']} → 「{r['character']}」已標成已發放。"
        try:
            user = self.bot.get_user(int(r["user_id"])) or await self.bot.fetch_user(int(r["user_id"]))
            await user.send(f"🎁 你在 **{interaction.guild.name}** 用活躍點數兌換的{emoji}**{r['name']}**"
                            f"已經發放到「{r['character']}」了，請到遊戲裡確認！")
        except discord.HTTPException:
            notice += "（私訊玩家失敗，可能沒開私訊）"
        except Exception:
            traceback.print_exc()
        e2, view = self._records_page(interaction.guild_id, notice=notice)
        await interaction.response.edit_message(embed=e2, view=view, allowed_mentions=NO_PINGS)


async def setup(bot):
    await bot.add_cog(ActivityCog(bot))
