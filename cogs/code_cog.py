"""兌換碼：玩家私訊 bot 兌換碼，選一個伺服器領獎。每個兌換碼每人只能領一次（不分伺服器）。
兌換碼寫在 data/town/codes.json，紀錄在 town_code_redemptions。"""
import time
import traceback

import discord
from discord.ext import commands

from utils import event_service as ev_svc
from utils import town_service as svc
from utils.town_service import TownError

MAX_OPTIONS = 25  # Discord 選單的上限


class CodeSelect(discord.ui.DynamicItem[discord.ui.Select], template=r"towncode:(?P<code_id>[a-z0-9_]+)"):
    """選要在哪個伺服器領獎；custom_id 帶著兌換碼 id，bot 重啟後仍可使用。"""
    def __init__(self, code_id, options=None):
        super().__init__(discord.ui.Select(custom_id=f"towncode:{code_id}", options=options or [],
                                           placeholder="選擇要領獎的伺服器"))
        self.code_id = code_id

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(match["code_id"])

    async def callback(self, interaction):
        values = interaction.data.get("values", [])
        if values:
            await interaction.client.get_cog("CodeCog").on_pick(interaction, self.code_id, int(values[0]))


class CodeCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    async def cog_load(self):
        self.bot.add_dynamic_items(CodeSelect)

    async def cog_unload(self):
        self.bot.remove_dynamic_items(CodeSelect)

    @property
    def town(self):
        return self.bot.get_cog("TownCog")

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if message.guild is not None or message.author.bot or not message.content.strip() or self.town is None:
            return
        try:
            text, view = self.offer(message.author.id, message.content, int(time.time()))
        except TownError as e:
            text, view = str(e), None
        await message.channel.send(text, **({"view": view} if view else {}))

    def offer(self, user_id, raw, now):
        """檢查兌換碼，回傳 (訊息, 選伺服器的選單)；不能領就丟 TownError。"""
        db, content = self.town.db, self.town.content
        code_id = svc.find_code(content, raw)
        if code_id is None:
            raise TownError("找不到這個兌換碼，請確認有沒有打錯。直接把兌換碼傳給我就可以領獎。")
        db.check_code(user_id, code_id, now)
        guilds = [g for g in map(self.bot.get_guild, db.player_guilds(user_id)) if g is not None]
        if not guilds:
            raise TownError("你還沒有開始經營小鎮。先到伺服器輸入 `/小鎮`，再回來傳一次兌換碼。")
        c = content.codes[code_id]
        if svc.code_has_packets(c):
            guilds = [g for g in guilds if self._packet_event(g.id, now)]
            if not guilds:
                raise TownError("這個獎勵是紅包，只能領到有舉辦紅包活動的伺服器，而且你要在那裡有小鎮。")
        view = discord.ui.View(timeout=None)
        view.add_item(CodeSelect(code_id, [discord.SelectOption(label=g.name[:100], value=str(g.id), emoji="🏡")
                                           for g in guilds[:MAX_OPTIONS]]))
        head = f"{c['message']}\n\n" if c.get("message") else f"{c['emoji']} **{c['name']}**："
        return (f"{head}可以領取 **{svc.code_reward_text(content, c)}**！\n"
                "要領到哪個伺服器的小鎮？每人只能領一次，選好就不能更改。"), view

    def _packet_event(self, guild_id, now):
        """這個伺服器正在舉辦的紅包活動，沒有就回傳 None。"""
        ev = ev_svc.current_event(self.town.content, now) if self.town._is_activity_guild(guild_id) else None
        return ev if ev and ev["type"] == "redpacket" else None

    async def on_pick(self, interaction, code_id, guild_id):
        try:
            guild = self.bot.get_guild(guild_id)
            if guild is None or self.town is None:
                raise TownError("現在沒辦法領到這個伺服器，請重新傳一次兌換碼。")
            uid, now, content = interaction.user.id, int(time.time()), self.town.content
            packets = svc.code_has_packets(content.codes.get(code_id, {}))
            ev = self._packet_event(guild_id, now) if packets else None
            if packets and ev is None:
                raise TownError("這個伺服器現在沒有紅包活動，請重新傳一次兌換碼。")
            c = self.town.db.redeem_code(guild_id, uid, code_id, now)
            if ev:  # 建立活動紀錄，沒開過活動頁的人結算時也會自動打開紅包
                self.town.act.redpacket.state(guild_id, uid, ev, now)
            text = ((f"{c['message']}\n\n" if c.get("message") else f"{c['emoji']} ") + f"領取成功！**{svc.code_reward_text(content, c)}**已經放進你在 **{guild.name}** 的小鎮。\n"
                    + self.town._home_link(guild_id, interaction.user.id))
        except TownError as e:
            text = str(e)
        except Exception:
            traceback.print_exc()
            await interaction.response.send_message("發生了一點問題，請稍後再試。")
            return
        await interaction.response.edit_message(content=text, view=None)


async def setup(bot):
    await bot.add_cog(CodeCog(bot))
