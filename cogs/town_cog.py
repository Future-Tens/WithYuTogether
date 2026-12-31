import json
import os
import time
import traceback
from datetime import datetime

import discord
from discord import app_commands
from discord.ext import commands, tasks

from utils import event_service as ev_svc
from utils import town_service as svc
from utils.activity_db import ActivityDB
from utils.announce import send_announcement
from utils.redpacket_db import NOTIFY_FAILED, NOTIFY_ON
from utils.town_db import TownDB
from utils.town_service import Content, TownError

# 訪客專用（擁有者不能對自己用）、雙方都能用、其餘皆為擁有者專用
VISITOR_ACTIONS = {"water", "like"}
SHARED_ACTIONS = {"pest"}

RANK_KINDS = {
    "assets": ("💰", "總資產", "風幣"),
    "weekly": ("📈", "本週收入", "風幣"),
    "likes": ("❤️", "人氣", "讚"),
    "rare": ("🌈", "稀有收藏", "份"),
    "quests": ("📜", "任務", "個"),
}
MEDALS = ["🥇", "🥈", "🥉"]
ACH_CATEGORIES = {"checkin": "📅 簽到", "farm": "🌱 場地", "mine": "⛏️ 礦工與工具", "workshop": "🏭 工坊",
                  "social": "🤝 社交", "wealth": "💰 財富", "job": "🏛️ 職業", "quest": "📜 任務", "event": "🎪 活動限定"}
# 只是切換頁面的動作，不需要檢查成就（"ach" 不在這裡：打開成就頁時順便補發舊存檔的成就）
NOTIFY_LABELS = {"off": "通知：關", "each": "通知：每格", "all": "通知：全部"}
NAV_ACTIONS = {"home", "refresh", "farm", "hall", "jobpick", "shop", "rank", "plantpick", "quest", "workshop", "trader", "gsellperf",
               "event", "activity", "actpick", "bag", "fest", "festpick", "achcat"}
# 移除礦坑（v1.6）前的舊訊息上還留著的按鈕
REMOVED_MINE_ACTIONS = {"mine", "minego", "minecollect", "sellores"}
# 貿易商的賣出按鈕：action -> (sell_goods 的 mode, 品質)
GOODS_SELL = {"gsellone": ("one", "normal"), "gsellnormal": ("all", "normal"), "gsellfine": ("all", "fine"),
              "gsellperfok": ("all", "perfect"), "gsellup": ("rising", "normal")}
SPARK = "▁▂▃▄▅▆▇█"
GREEN = discord.Color.from_rgb(87, 168, 75)
BROWN = discord.Color.from_rgb(166, 124, 82)
NO_PINGS = discord.AllowedMentions.none()
GUIDE_URL = "https://future-tens.github.io/WithYuTogether/"
EVENT_GUIDE_URL = GUIDE_URL + "event.html"  # 限定活動介紹：每期活動都更新同一頁
PURPLE = discord.Color.from_rgb(155, 89, 182)


def load_activity_guilds(path="config.json"):
    """config.json 的 activity_guild_id：一個 id 或 id 的陣列，回傳 int 的 frozenset。
    沒填（或讀不到）就是空集合，活躍系統與期間活動都關閉；認不得的值會略過。"""
    try:
        with open(path, "r", encoding="utf-8") as f:
            raw = json.load(f).get("activity_guild_id")
    except (OSError, ValueError):
        return frozenset()
    ids = set()
    for gid in raw if isinstance(raw, list) else [raw]:
        try:
            if gid:
                ids.add(int(gid))
        except (ValueError, TypeError):
            print(f"⚠️ config.json 的 activity_guild_id 有認不得的值：{gid!r}")
    return frozenset(ids)


def progress_bar(done, total, width=10):
    filled = round(width * done / total) if total else width
    return "▰" * filled + "▱" * (width - filled)


def fmt_time(ts):
    """固定的台灣時間文字，例如 2027/1/2（六）21:10；不像 <t:…:F> 會跟著看的人的語言變。"""
    d = datetime.fromtimestamp(ts, svc.TPE)
    return f"{d.year}/{d.month}/{d.day}（{'一二三四五六日'[d.weekday()]}）{d:%H:%M}"


def fmt_duration(seconds):
    seconds = int(seconds)
    h, m = divmod(seconds // 60, 60)
    if h and m:
        return f"{h} 小時 {m} 分"
    if h:
        return f"{h} 小時"
    return f"{max(m, 1)} 分鐘"


# ==========================================
# 🔘 持久化元件：custom_id 帶著動作與農場主人，機器人重啟後仍可使用
# ==========================================

class TownButton(discord.ui.DynamicItem[discord.ui.Button],
                 template=r"town:(?P<action>[a-z_]+):(?P<owner>[0-9]+)(?::(?P<arg>[a-z0-9_]+))?"):
    def __init__(self, action, owner, arg=None, *, label=None, emoji=None,
                 style=discord.ButtonStyle.secondary, disabled=False, row=None):
        custom_id = f"town:{action}:{owner}" + (f":{arg}" if arg else "")
        super().__init__(discord.ui.Button(label=label, emoji=emoji, style=style, disabled=disabled,
                                           row=row, custom_id=custom_id))
        self.action, self.owner, self.arg = action, int(owner), arg

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(match["action"], match["owner"], match["arg"])

    async def callback(self, interaction):
        await interaction.client.get_cog("TownCog").on_action(interaction, self.action, self.owner, self.arg)


BLANK_LINE = "\n\u200b"  # Discord 會去掉結尾的空白，所以用零寬字元撐住


def space_out(embed, keep_header=False):
    """每個段落之間空一行：說明文字、每個整行欄位、每排並排欄位後面各一行，最後一段不加。
    keep_header：最上面那排並排欄位（首頁的風幣、簽到、人氣）後面不加。所有頁面都由 render 統一呼叫。"""
    fields = embed.fields
    if embed.description and fields:
        embed.description += BLANK_LINE
    header = keep_header
    for i, f in enumerate(fields[:-1]):
        if f.inline and fields[i + 1].inline:
            continue  # 同一排還沒結束
        skip, header = f.inline and header, False
        if not skip and len(f.value) + len(BLANK_LINE) <= 1024:
            embed.set_field_at(i, name=f.name, value=f.value + BLANK_LINE, inline=f.inline)


class TownSelect(discord.ui.DynamicItem[discord.ui.Select],
                 template=r"townsel:(?P<action>[a-z_]+):(?P<owner>[0-9]+)(?::(?P<arg>[a-z0-9_]+))?"):
    def __init__(self, action, owner, arg=None, *, options=None, placeholder=None, row=None, disabled=False):
        custom_id = f"townsel:{action}:{owner}" + (f":{arg}" if arg else "")
        super().__init__(discord.ui.Select(custom_id=custom_id, options=options or [],
                                           placeholder=placeholder, row=row, disabled=disabled))
        self.action, self.owner, self.arg = action, int(owner), arg

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(match["action"], match["owner"], match["arg"])

    async def callback(self, interaction):
        values = interaction.data.get("values", [])
        await interaction.client.get_cog("TownCog").on_action(
            interaction, self.action, self.owner, self.arg, values[0] if values else None)


class TownUserSelect(discord.ui.DynamicItem[discord.ui.UserSelect], template=r"townuser:visit"):
    """選成員去拜訪。誰都能用，結果只有選的人看得到。"""
    def __init__(self, *, placeholder="選擇要拜訪的成員", row=None):
        super().__init__(discord.ui.UserSelect(custom_id="townuser:visit", placeholder=placeholder, row=row))

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls()

    async def callback(self, interaction):
        values = interaction.data.get("values", [])
        if values:
            await interaction.client.get_cog("TownCog").on_visit_pick(interaction, int(values[0]))


# ==========================================
# 🏡 小鎮
# ==========================================

class TownCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.content = Content()
        self.db = TownDB(self.content)
        s = self.content.settings
        self.max_plots = s["start"]["plots"] + len(s["plots"])
        # 活躍系統與期間活動只在 config.json 指定的伺服器開放
        self.activity_guilds = load_activity_guilds()
        self.db.activity_guilds = frozenset(str(g) for g in self.activity_guilds)
        self.act = ActivityDB(self.db)
        for gid in self.activity_guilds:
            self.act.seed_prizes(gid, int(time.time()))

    async def cog_load(self):
        self.bot.add_dynamic_items(TownButton, TownSelect, TownUserSelect)
        self.quest_loop.start()
        self.notify_loop.start()

    async def cog_unload(self):
        self.quest_loop.cancel()
        self.notify_loop.cancel()
        self.bot.remove_dynamic_items(TownButton, TownSelect, TownUserSelect)

    # ---------- 任務牆排程與公告 ----------

    @tasks.loop(minutes=1)
    async def quest_loop(self):
        """每分鐘補一次各伺服器的任務牆，傳說以上的新任務發公告。"""
        now = int(time.time())
        for gid in self.db.quest_guilds():
            await self._refresh_quests(self.bot.get_guild(int(gid)), int(gid), now)
        for gid in self.activity_guilds:
            await self._event_tick(self.bot.get_guild(gid), gid, now)

    @quest_loop.before_loop
    async def _before_quest_loop(self):
        await self.bot.wait_until_ready()

    @quest_loop.error
    async def _quest_loop_error(self, error):
        traceback.print_exception(error)

    # ---------- 私訊通知 ----------

    @tasks.loop(minutes=1)
    async def notify_loop(self):
        """每分鐘檢查開了通知的玩家，場地成熟／快過熟、工坊做好就私訊（同一分鐘的事件合併成一則）。"""
        now = int(time.time())
        for ev in self.db.pending_notifications(now):
            guild = self.bot.get_guild(int(ev["guild_id"]))
            if guild is None:
                continue
            try:
                user = self.bot.get_user(int(ev["user_id"])) or await self.bot.fetch_user(int(ev["user_id"]))
                await user.send(self._notify_text(guild, ev))
            except discord.Forbidden:
                self.db.disable_notify(ev["guild_id"], ev["user_id"])
            except discord.HTTPException:
                traceback.print_exc()
        await self._notify_packets(now)

    async def _notify_packets(self, now):
        """限定活動的紅包做好就私訊。預設開啟，跟一般場地的通知分開，在活動頁面開關。"""
        ev = ev_svc.current_event(self.content, now)
        if ev is None or ev["type"] != "redpacket":
            return
        rp = self.act.redpacket
        for gid in self.activity_guilds:
            guild = self.bot.get_guild(gid)
            if guild is None:
                continue
            for uid in rp.pending_notifications(gid, ev, now):
                try:
                    user = self.bot.get_user(int(uid)) or await self.bot.fetch_user(int(uid))
                    await user.send(f"{ev['emoji']} 你在 **{guild.name}** 的紅包做好了，快去收起來再做下一個！\n"
                                    + self._home_link(gid, uid, f"{ev['emoji']} {self._event_title(ev)}") + "\n"
                                    "-# 不想收到紅包通知可以在活動頁面按「🔔 紅包通知」關閉")
                except discord.Forbidden:
                    rp.notify_failed(gid, uid, ev)
                except discord.HTTPException:
                    traceback.print_exc()

    @notify_loop.before_loop
    async def _before_notify_loop(self):
        await self.bot.wait_until_ready()

    @notify_loop.error
    async def _notify_loop_error(self, error):
        traceback.print_exception(error)

    def _home_link(self, guild_id, user_id, button=None):
        """私訊最後的連結：直接跳到玩家最新的小鎮訊息；沒有紀錄就連到最多人開小鎮的頻道，再沒有才連到伺服器。
        button = 要按的按鈕。訊息網址和 <#頻道> 在 Discord 都會顯示成頻道，只有伺服器的網址不會。"""
        home, press = self.db.home_message(guild_id, user_id), f"，按「{button}」" if button else ""
        if home is None:
            guild = self.bot.get_guild(int(guild_id))
            channel = next((c for c in self.db.town_channels(guild_id) if guild and guild.get_channel_or_thread(c)), None)
            if channel:
                return f"到 <#{channel}> 輸入 `/小鎮`{press}"
            return f"到伺服器輸入 `/小鎮`{press}～ https://discord.com/channels/{guild_id}"
        return (f"點連結回到你的小鎮{press}～ https://discord.com/channels/{guild_id}/{home[0]}/{home[1]}\n"
                "-# 找不到訊息的話，重新輸入 `/小鎮` 就好")

    def _notify_text(self, guild, ev):
        w = svc.words(self.content, ev["job"])

        def plot_name(s):
            crop = self.content.crops[ev["plots"][s]["crop_id"]]
            return f"第 {s} 格{crop['emoji']}{crop['name']}"
        lines = [f"🔔 你在 **{guild.name}** 的小鎮有新動態！"]
        if ev["ready"]:
            head = f"{w['icon']} {w['plot']}全部{w['ready']}了" if ev["all_ready"] else f"{w['icon']} {w['ready']}了"
            lines.append(f"{head}：{'、'.join(plot_name(s) for s in ev['ready'])}")
        for s, at in ev["warn"]:
            lines.append(f"⏰ {plot_name(s)} <t:{at}:R> 就會{w['overripe']}（只能賣一半），快去{w['harvest']}！")
        if ev.get("crafts"):
            recipes = self.content.workshop["recipes"]
            names = "、".join(f"{recipes[c['recipe_id']]['emoji']}{recipes[c['recipe_id']]['name']}" for c in ev["crafts"])
            lines.append(f"🏭 工坊做好了：{names}，可以領取")
        lines.append(self._home_link(ev["guild_id"], ev["user_id"]))
        lines.append("-# 不想收到通知可以在小鎮首頁按「🔔 通知」切換或關閉")
        return "\n".join(lines)

    async def _refresh_quests(self, guild, guild_id, now):
        for q in self.db.refresh_quests(guild_id, now):
            rar = self.content.quests["rarities"][q["rarity"]]
            if rar.get("announce") and guild is not None:
                # 新任務出現只發到公告頻道；沒設定就不發
                await send_announcement(
                    guild, f"📜 {svc.job_label(self.content, q['job'])}的任務牆出現了{rar['emoji']} **{rar['name']}任務**！"
                           f"需要 {self._req_text(q['requirements'])}，獎勵 **{self._reward_text(q, now)}**，"
                           f"<t:{q['expires_at']}:R> 過期。輸入 `/小鎮` 搶先完成吧！",
                    allowed_mentions=NO_PINGS)

    async def _event_tick(self, guild, guild_id, now):
        """期間活動開始時發公告；已結束的活動結算（公共設施照目前貢獻結算）。"""
        r = self.act.event_tick(guild_id, now)
        if guild is None:
            return
        for ev in r["started"]:
            if ev["type"] == "redpacket":
                await send_announcement(
                    guild, f"{ev['emoji']} 期間活動 **{ev['name']}** 開始了！到 `/小鎮` 首頁按「{ev['emoji']} {self._event_title(ev)}」"
                           f"生產紅包、開出風點，<t:{ev['end_at']}:R> 結束。風點前三名可以拿到限定稱號！"
                           f"\n📖 活動介紹：{EVENT_GUIDE_URL}", allowed_mentions=NO_PINGS)
                continue
            await send_announcement(
                guild, f"🎪 新的期間活動開始了：{ev['emoji']} **{ev['name']}**！<t:{ev['end_at']}:R> 結束。"
                       f"\n在 `/小鎮` 首頁按「{ev['emoji']} {self._event_title(ev)}」參加，每次參加得 5 活躍點數（每天最多 50 點）。"
                       f"\n📖 活動介紹：{EVENT_GUIDE_URL}",
                allowed_mentions=NO_PINGS)
        for st in r["settled"]:
            if st["event"]["type"] == "redpacket":
                await send_announcement(guild, self._redpacket_result_text(st), allowed_mentions=NO_PINGS)
                continue
            ev = st["event"] or {"emoji": "🎪", "name": "期間活動"}
            text = f"🎪 期間活動 {ev['emoji']} **{ev['name']}** 結束了！這期一共蓋好了 **{st['built']}** 座公共設施。"
            if st["payouts"]:
                total = sum(p[3] for p in st["payouts"])
                if total:
                    text += (f"\n最後一座「{st['building']}」還沒蓋完，已經照目前的貢獻發給 {len(st['payouts'])} 位居民"
                             f"共 {total:,} 風幣。")
                else:
                    text += f"\n感謝所有參與的居民，最後一座「{st['building']}」也有 {len(st['payouts'])} 位居民出力！"
            await send_announcement(guild, text, allowed_mentions=NO_PINGS)

    def _redpacket_result_text(self, st):
        ev, lines = st["event"], []
        for i, r in enumerate(st["top"]):
            lines.append(f"{MEDALS[i]} **{r['name'] or '<@' + r['user_id'] + '>'}** — {r['points']:,} 風點"
                         f"，獲得稱號【{self.content.achievements[r['title']]['name']}】")
        return (f"{ev['emoji']} 期間活動 **{ev['name']}** 結束了！沒開的紅包都已經自動打開。\n"
                + ("\n".join(lines) + "\n到「🏅 成就」就能裝備稱號！" if lines else "這次沒有人開出風點。"))

    def _facility_done_text(self, done):
        emoji = ev_svc.building_emoji(self.content, done["building"])
        lines = [f"{emoji} 公共設施「**{done['building']}**」蓋好了！"]
        total = sum(p[3] for p in done["payouts"])
        top = done["payouts"][:3]
        if top:
            lines.append("貢獻前 3 名：" + "　".join(
                f"{MEDALS[i]} {name or f'<@{uid}>'}（" + (f"+{gold:,} 風幣" if total else f"貢獻 {v:,}") + "）"
                for i, (uid, name, v, gold) in enumerate(top)))
        nxt = ev_svc.building_emoji(self.content, done["next"])
        if total:
            lines.append(f"一共發給 {len(done['payouts'])} 位居民 {total:,} 風幣。下一座{nxt}「{done['next']}」已經開工！")
        else:
            lines.append(f"感謝 {len(done['payouts'])} 位居民的貢獻！下一座{nxt}「{done['next']}」已經開工！")
        return "\n".join(lines)

    def _achievement_notes(self, g, user, now):
        """發放新成就，回傳 (通知文字行, 公告)。"""
        new = self.db.check_achievements(g, user, now)
        if not new:
            return [], []
        name = self.db.snapshot(g, user)["player"]["name"]
        lines, announces = [], []
        for aid in new:
            a = self.content.achievements[aid]
            lines.append(f"🏅 解鎖成就「{a['emoji']} {a['name']}」！可以到「🏅 成就」裝備稱號。")
            if a.get("announce"):
                announces.append(f"🏅 **{name}** 解鎖了稀有成就「{a['emoji']} {a['name']}」：{a['desc']}！")
        return lines, announces

    def _reward_text(self, q, now):
        """任意產物的任務依實際交出的東西計價，完成前只能顯示最低值。完成後的 reward 是實際拿到的，已含加倍。"""
        if q["status"] == "done":
            return f"{q['reward']:,} 風幣"
        return f"{q['reward']:,}{self._mult_text(now)} 風幣" + ("起" if svc.has_wildcard(q["requirements"]) else "")

    def _mult_text(self, now):
        """任務加倍期間接在金額後面的「(x1.5)」，平常是空字串。"""
        mult = svc.quest_mult(self.content, now)
        return f"(x{mult:g})" if mult != 1 else ""

    def _req_text(self, requirements):
        parts = []
        for r in requirements:
            info = svc.requirement_info(self.content, r["match"])
            parts.append(f"{info['emoji']}{info['name']} ×{r['qty']}")
        return "、".join(parts)

    # ---------- 指令 ----------

    @app_commands.command(name="小鎮", description="打開你的小鎮，或拜訪別人的小鎮")
    @app_commands.guild_only()
    @app_commands.rename(member="成員")
    @app_commands.describe(member="要拜訪的成員（不填就是打開自己的小鎮）")
    async def town(self, interaction: discord.Interaction, member: discord.Member | None = None):
        now = int(time.time())
        g = interaction.guild_id
        notice = None
        if member and member.id != interaction.user.id:
            # 拜訪別人：只有自己看得到，只留訪客按鈕和重新整理
            if member.bot or not self.db.player_exists(g, member.id):
                await interaction.response.send_message(
                    f"{member.display_name} 還沒有開始經營小鎮。", ephemeral=True)
                return
            embed, view = self.render("visit", g, member.id, now)
            await interaction.response.send_message(embed=embed, view=view, ephemeral=True,
                                                    allowed_mentions=NO_PINGS)
            return
        else:
            owner = interaction.user.id
            if self.db.ensure_player(g, owner, interaction.user.display_name, now):
                start = self.content.settings["start"]
                notice = f"🎉 歡迎來到小鎮！你拿到了 {start['plots']} 格場地和 {start['gold']} 風幣。"
            elif self.db.pop_notify_failed(g, owner):
                notice = "⚠️ 私訊失敗，通知已關閉，請開啟伺服器私訊後再按「🔕 通知」打開。"
        embed, view = self.render("home", g, owner, now, notice=notice)
        sent = await interaction.response.send_message(embed=embed, view=view, allowed_mentions=NO_PINGS)
        if sent.message_id and interaction.channel_id:
            old = self.db.swap_home_message(g, owner, interaction.channel_id, sent.message_id)
            if old:
                await self._delete_message(*old)

    async def _delete_message(self, channel_id, message_id):
        """刪掉 bot 自己之前發的小鎮訊息；已經不在或沒權限就算了。"""
        try:
            await self.bot.get_partial_messageable(channel_id).get_partial_message(message_id).delete()
        except discord.HTTPException:
            pass

    @app_commands.command(name="小鎮說明", description="打開小鎮的玩法指南網頁")
    async def town_guide(self, interaction: discord.Interaction):
        embed = discord.Embed(title="📖 小鎮玩法指南", url=GUIDE_URL, color=GREEN,
                              description="職業、收成、稀有產物、拜訪朋友的完整說明都在這裡。")
        view = discord.ui.View()
        view.add_item(discord.ui.Button(label="打開玩法指南", emoji="📖", url=GUIDE_URL))
        await interaction.response.send_message(embed=embed, view=view, ephemeral=True)

    # ---------- 按鈕與選單 ----------

    async def on_action(self, interaction: discord.Interaction, action, owner, arg, value=None):
        if interaction.guild_id is None:
            return
        g, user, now = interaction.guild_id, interaction.user.id, int(time.time())
        try:
            if action in VISITOR_ACTIONS or action in SHARED_ACTIONS:
                await self._helper_action(interaction, action, g, owner, user, arg, now)
                return
            if action == "visitpick":  # 首頁的「拜訪」：誰按都可以，跳出只有自己看得到的成員選單
                view = discord.ui.View(timeout=None)
                view.add_item(TownUserSelect())
                await interaction.response.send_message("🏘️ 要去誰的小鎮逛逛？", view=view, ephemeral=True)
                return
            if action == "visit":  # 訪客畫面的重新整理
                embed, view = self.render("visit", g, owner, now)
                await interaction.response.edit_message(embed=embed, view=view, allowed_mentions=NO_PINGS)
                return
            if user != owner:
                raise TownError(f"這是 <@{owner}> 的小鎮喔！輸入 `/小鎮` 打開你自己的。")
            if action in REMOVED_MINE_ACTIONS:
                raise TownError("⛏️ 共用礦坑已經移除，礦石都換成風幣了。想挖礦可以到「🏛️ 鎮公所」當礦工！請重新輸入 `/小鎮`。")
            if action in ("quest", "questgo"):
                await self._refresh_quests(interaction.guild, g, now)
            page, page_arg, notice, announces = self._owner_action(action, g, owner, arg, value, now,
                                                                   name=interaction.user.display_name)
            if action not in NAV_ACTIONS:
                lines, ach_announces = self._achievement_notes(g, owner, now)
                notice = "\n".join(filter(None, [notice, *lines])) or None
                announces += ach_announces
            embed, view = self.render(page, g, owner, now, arg=page_arg, notice=notice)
            await interaction.response.edit_message(embed=embed, view=view, allowed_mentions=NO_PINGS)
            msg = interaction.message
            if msg is not None and not msg.flags.ephemeral:
                self.db.remember_home_message(g, owner, msg.channel.id, msg.id)
            for text in announces:
                await send_announcement(interaction.guild, text, fallback=interaction.channel,
                                        allowed_mentions=NO_PINGS)
        except TownError as e:
            await self._reply_error(interaction, str(e))
        except Exception:
            traceback.print_exc()
            await self._reply_error(interaction, "發生了一點問題，請稍後再試，或重新輸入 `/小鎮`。")

    async def on_visit_pick(self, interaction: discord.Interaction, target):
        """成員選單選好了：把這則只有自己看得到的訊息換成對方的訪客畫面。"""
        if interaction.guild_id is None:
            return
        g, now = interaction.guild_id, int(time.time())
        try:
            if target == interaction.user.id:
                raise TownError("這是你自己喔！輸入 `/小鎮` 打開你的小鎮。")
            if not self.db.player_exists(g, target):
                raise TownError(f"<@{target}> 還沒有開始經營小鎮。")
            embed, view = self.render("visit", g, target, now)
            await interaction.response.edit_message(content=None, embed=embed, view=view, allowed_mentions=NO_PINGS)
        except TownError as e:
            await self._reply_error(interaction, str(e))
        except Exception:
            traceback.print_exc()
            await self._reply_error(interaction, "發生了一點問題，請稍後再試，或重新輸入 `/小鎮`。")

    async def _reply_error(self, interaction, text):
        if interaction.response.is_done():
            await interaction.followup.send(text, ephemeral=True)
        else:
            await interaction.response.send_message(text, ephemeral=True)

    async def _helper_action(self, interaction, action, g, owner, user, arg, now):
        """澆水、按讚（訪客）與除蟲（雙方）；畫面文字依場地主人的職業。"""
        is_owner = user == owner
        if action in VISITOR_ACTIONS and is_owner:
            raise TownError("這是幫朋友用的按鈕喔！去別人的小鎮按吧。")
        if not is_owner:
            self.db.ensure_player(g, user, interaction.user.display_name, now)

        snap = self.db.snapshot(g, owner)
        w = svc.words(self.content, svc.player_job(snap["player"]))
        if action == "water":
            r = self.db.water(g, owner, user, now)
            text = (f"{w['water_emoji']} 你幫 <@{owner}> 的 {len(r['slots'])} 格{w['plot']}全部{w['water']}了，"
                    f"剩下的時間縮短 {self.content.settings['social']['water_speedup']:.0%}！"
                    f"你得到 **{r['reward']} 風幣**。"
                    + (f"今天還能幫忙 {r['remaining']} 次。" if r["remaining"] else "今天的幫忙用完了，明天再來吧！"))
        elif action == "like":
            r = self.db.like(g, owner, user, now)
            text = f"❤️ 你幫 <@{owner}> 的小鎮按了讚！目前人氣 {r['likes']}。"
        else:  # pest
            r = self.db.clear_pests(g, owner, user, now)
            n = len(r["slots"])
            text = (f"{w['pest_emoji']} {w['pest_fix']}完成，處理了 {n} 格！" if is_owner
                    else f"{w['pest_emoji']} 你幫 <@{owner}> {w['pest_fix']}，處理了 {n} 格，得到 {r['reward']} 風幣！")
        if r.get("activity"):
            text += f"\n🎁 活躍點數 +{r['activity']}"

        lines, ach_announces = self._achievement_notes(g, user, now)
        text = "\n".join([text, *lines])
        for a in ach_announces:
            await send_announcement(interaction.guild, a, fallback=interaction.channel, allowed_mentions=NO_PINGS)
        if arg == "visit":
            # 訪客自己的訪客畫面（ephemeral）：結果寫在畫面上方
            embed, view = self.render("visit", g, owner, now, notice=text)
            await interaction.response.edit_message(embed=embed, view=view, allowed_mentions=NO_PINGS)
            return
        page = arg if arg in ("home", "farm") else "home"
        embed, view = self.render(page, g, owner, now, notice=text if is_owner else None)
        if is_owner:
            await interaction.response.edit_message(embed=embed, view=view, allowed_mentions=NO_PINGS)
        else:
            await interaction.response.send_message(text, ephemeral=True)
            await interaction.message.edit(embed=embed, view=view, allowed_mentions=NO_PINGS)

    def _owner_action(self, action, g, owner, arg, value, now, name=None):
        """回傳 (頁面, 頁面參數, 通知文字, 要公告的訊息)。name 是按按鈕的人當下的伺服器暱稱（兌換虛寶時記錄）。"""
        db, content = self.db, self.content
        w = svc.words(content, svc.player_job(db.snapshot(g, owner)["player"]))
        if action in ("home", "refresh"):
            return "home", None, None, []
        if action in ("farm", "shop", "quest", "ach", "hall", "bag", "fest"):
            return action, None, None, []
        if action == "festpick":
            if arg not in content.festivals["festivals"]:
                raise TownError("這個按鈕已經失效了，請重新打開慶典。")
            return "fest", arg, None, []
        if action == "festgo":
            r = db.cast_festival(g, owner, arg, now)
            f, who = content.festivals["festivals"][arg], db.snapshot(g, owner)["player"]["name"]
            what = f"延長了 {f['days']} 天" if r["extended"] else "開始了"
            return "fest", None, f"{f['emoji']} 花了 {r['price']:,} 風幣，**{f['name']}**{what}！<t:{r['ends_at']}:R> 結束。", [
                f"🎆 **{who}** 花了 {r['price']:,} 風幣施放全服慶典，{f['emoji']} **{f['name']}**{what}！\n"
                f"{f['desc']}\n⏰ 到 **{fmt_time(r['ends_at'])}** 結束（<t:{r['ends_at']}:R>），全鎮都有效！"]
        if action == "jobpick":
            if arg not in content.jobs:
                raise TownError("這個按鈕已經失效了，請重新打開鎮公所。")
            return "jobpick", arg, None, []
        if action == "jobinit":  # 第一次選擇，免費；選過的人按舊按鈕只會被拒絕，不會扣款
            db.choose_job(g, owner, arg, now)
            nw = svc.words(content, arg)
            return "home", None, (f"🎉 你現在是{svc.job_label(content, arg)}了！按「{nw['icon']} {nw['plot']}」開始{nw['plant']}吧，"
                                  "別忘了每天「📅 簽到」。"), []
        if action == "jobgo":
            r = db.change_job(g, owner, arg, now)
            nw = svc.words(content, arg)
            who = db.snapshot(g, owner)["player"]["name"]
            return "home", None, (f"🎉 花了 {r['price']:,} 風幣，轉職成{svc.job_label(content, arg)}！"
                                  f"原本的{w['plot']}都變成了{nw['plot']}，等級不變。"), [
                f"🏛️ **{who}** 從{svc.job_label(content, r['old'])}轉職成{svc.job_label(content, arg)}了！"]
        if action == "rank":
            return "rank", arg or "assets", None, []

        if action == "checkin":
            r = db.checkin(g, owner, now)
            text = f"📅 簽到成功！+{r['daily']} 風幣（累計 {r['total']} 天）"
            if r["milestone"]:
                text += f"\n🎁 累計 {r['total']} 天里程碑：額外 +{r['milestone']} 風幣！"
            if r.get("activity"):
                text += f"\n🎁 活躍點數 +{r['activity']}"
            return "home", None, text, []

        if action == "notify":
            mode = db.cycle_notify(g, owner, now)
            text = {
                "off": "🔕 已關閉私訊通知。",
                "each": f"🔔 通知：**每格**。每格{w['ready']}、快{w['overripe']}、工坊做好都會私訊你。",
                "all": f"🔔 通知：**全部**。所有使用中的{w['plot']}都{w['ready']}才私訊一次；快{w['overripe']}、工坊做好也會私訊你。",
            }[mode]
            if mode != "off":
                text += "\n-# 記得開啟這個伺服器的私訊，否則收不到通知。"
            return "home", None, text, []

        if action == "notifyset":  # 新玩家第一次開小鎮的詢問；回首頁時會自動接到選職業
            mode = db.answer_notify(g, owner, arg)
            text = {"off": "🔕 先不開通知。",
                    "each": "🔔 通知：**每格**。",
                    "all": "🔔 通知：**全部**。"}[mode] + "之後可以在小鎮首頁按「通知」切換。"
            if mode != "off":
                text += "\n-# 記得開啟這個伺服器的私訊，否則收不到通知。"
            return "home", None, text, []

        if action == "plantpick":
            return "plant", arg, None, []
        if action == "plant" and arg == "all":
            r = db.plant_all(g, owner, value, now)
            crop = r["crop"]
            ready = now + int(crop["grow_hours"] * svc.HOUR)
            slots = "、".join(str(s) for s in r["slots"])
            text = (f"{w['plant_emoji']} 一鍵{w['plant']}：第 {slots} 格開始{w['plant']}{crop['emoji']}{crop['name']}"
                    f"（花了 {r['cost']:,} 風幣），<t:{ready}:R> {w['ready']}。")
            if r["skipped"]:
                text += f"\n💸 風幣不夠，第 {'、'.join(str(s) for s in r['skipped'])} 格還空著。"
            return "farm", None, text, []
        if action == "plant":
            slot = int(arg)
            crop = db.plant(g, owner, slot, value, now)
            ready = now + int(crop["grow_hours"] * svc.HOUR)
            return "farm", None, f"{w['plant_emoji']} 第 {slot} 格開始{w['plant']}{crop['emoji']}{crop['name']}，<t:{ready}:R> {w['ready']}。", []
        if action in ("harvest", "harvestall"):
            results = db.harvest(g, owner, now, int(arg) if action == "harvest" else None)
            lines, announces = [], []
            name = db.snapshot(g, owner)["player"]["name"]
            for r in results:
                info = svc.item_info(content, r["item_id"])
                tier = svc.plot_tier(content, r["tier"])
                bonus = f" · {tier['emoji']}{tier['name']}{w['plot']}" if r["tier"] > 1 else ""
                parts, value = [], 0
                for item_id, n in r["items"]:
                    it = svc.item_info(content, item_id)
                    parts.append(f"{it['emoji']}{it['name']} ×{n}")
                    value += it["price"] * n
                lines.append(f"{w['harvest_emoji']} 第 {r['slot']} 格：{' ＋ '.join(parts)}（價值 {value:,} 風幣{bonus}）" + (" 🍁 豐收祭 +1" if r["festival"] else ""))
                if content.mutations[r["mutation"]].get("announce"):
                    announces.append(f"🌈 **{name}** {w['harvest']}了一份{info['emoji']}{info['name']}！快去 `/小鎮` 看看吧！")
            return "farm", None, "\n".join(lines), announces
        if action == "clearwither":
            slots = db.clear_withered(g, owner, now)
            return "farm", None, f"{w['withered_emoji']} 清除了第 {'、'.join(map(str, slots))} 格{w['withered']}的{w['product']}。", []

        if action in ("sell", "sellall"):
            r = db.sell(g, owner, now, value if action == "sell" else None)
            return "shop", None, f"💰 賣出 {r['count']} 件物品，獲得 {r['gold']:,} 風幣！", []
        if action in ("sellcrops", "sellcommon"):  # sellcommon：舊訊息上的按鈕
            label = "產物"
            r = db.sell(g, owner, now, common_only=True, kind="crop")
            text = f"💰 賣出 {r['count']} 件普通{label}，獲得 {r['gold']:,} 風幣！"
            if r["kept"]:
                text += f"\n⭐ 保留了 {r['kept']} 件稀有{label}，可以留著交任務。"
            return "shop", None, text, []
        if action == "unlock":
            r = db.unlock_plot(g, owner, now)
            return "shop", None, f"🟫 花了 {r['price']:,} 風幣，解鎖第 {r['plot_count']} 格{w['plot']}！", []
        if action == "plotup":
            r = db.upgrade_plot(g, owner, int(value), now)
            return "shop", None, (f"{r['emoji']} 花了 {r['price']:,} 風幣，第 {r['slot']} 格升級成{r['name']}{w['plot']}！"
                                  f"之後{w['harvest']} ×{r['yield_mult']}。"), []
        if action == "pickaxe":
            r = db.upgrade_pickaxe(g, owner, now)
            text = f"{w['tool_emoji']} 花了 {r['price']:,} 風幣，{w['tool']}升級到 Lv{r['level']}！"
            if r.get("unlocks"):
                text += f"\n🔓 {r['unlocks']}"
            return "shop", None, text, []

        if action == "workshop":
            return "workshop", None, None, []
        if action == "wsunlock":
            price = db.unlock_workshop(g, owner, now)
            return "workshop", None, f"🏭 花了 {price:,} 風幣解鎖工坊！選一個配方，開始做第一份加工品吧。", []
        if action == "wsslot":
            r = db.upgrade_workshop(g, owner, now)
            return "workshop", None, f"🔧 花了 {r['price']:,} 風幣，製作槽增加到 {r['slot']} 個！", []
        if action == "craft":
            r = db.craft(g, owner, value, now)
            rec = r["recipe"]
            used = "、".join(f"{svc.item_info(content, i)['emoji']}{svc.item_info(content, i)['name']} ×{n}"
                             for i, n in r["take"].items())
            return "workshop", None, (f"🏭 第 {r['slot']} 槽開始製作{rec['emoji']}{rec['name']}，<t:{r['ready_at']}:R> 完成。"
                                      f"\n-# 用掉了 {used}"), []
        if action == "wscollect":
            res = db.collect_workshop(g, owner, now)
            quals = content.workshop["qualities"]
            lines, announces = [], []
            name = db.snapshot(g, owner)["player"]["name"]
            for r in res:
                info = svc.item_info(content, r["item_id"])
                tag = {"fine": " ✨", "perfect": " 🎉 **完美！**"}.get(r["quality"], "")
                lines.append(f"📦 第 {r['slot']} 槽：{info['emoji']}{info['name']}{tag}")
                if quals[r["quality"]].get("announce"):
                    rec = content.workshop["recipes"][r["recipe_id"]]
                    announces.append(f"🌟 **{name}** 在工坊做出了**完美的{rec['emoji']}{rec['name']}**！")
            lines.append("-# 加工品可以拿去「🧳 貿易商」賣，或留著交任務")
            return "workshop", None, "\n".join(lines), announces
        if action == "trader":
            return "trader", value or arg, None, []
        if action == "gsellperf":
            return "trader", (arg, True), None, []
        if action in GOODS_SELL:
            mode, quality = GOODS_SELL[action]
            if mode != "rising" and arg not in content.workshop["recipes"]:
                raise TownError("這個按鈕已經失效了，請重新打開貿易商。")
            r = db.sell_goods(g, owner, now, mode, None if mode == "rising" else arg, quality)
            sold = "、".join(f"{svc.item_info(content, i)['emoji']}{svc.item_info(content, i)['name']} ×{n}"
                             for i, n in r["sold"].items())
            text = f"💰 賣給貿易商：{sold}，獲得 **{r['gold']:,} 風幣**！"
            if r["kept"]:
                text += f"\n📜 保留了 {r['kept']} 個給任務牆。"
            return "trader", arg if arg in content.workshop["recipes"] else None, text, []

        if action == "questgo":
            r = db.deliver_quest(g, owner, int(arg), now)
            q = r["quest"]
            rar = content.quests["rarities"][q["rarity"]]
            gave = "、".join(f"{svc.item_info(content, i)['emoji']}{svc.item_info(content, i)['name']} ×{n}"
                             for i, n in r["taken"].items())
            text = f"📜 完成了{rar['emoji']}{rar['name']}任務！交出 {gave}，獲得 **{r['reward']:,} 風幣**！"
            announces = []
            if rar.get("announce"):
                name = db.snapshot(g, owner)["player"]["name"]
                announces.append(f"🎉 **{name}** 完成了{rar['emoji']} **{rar['name']}任務**，獲得 {r['reward']:,} 風幣！")
            return "quest", None, text, announces
        if action in ("event", "rpstart", "rpharvest", "rpup", "rpnotify", "rpopen"):
            return self._redpacket_action(action, g, owner, arg, now)
        if action in ("evdonate", "activity", "actpick", "actredeem"):
            return self._activity_action(action, g, owner, arg, now, name)
        if action == "achcat":
            return "ach", value, None, []
        if action == "title":  # arg = 目前選的分類，換完稱號停在同一類
            aid = None if value == "none" else value
            if aid is not None and aid not in content.achievements:
                raise TownError("沒有這個稱號。")
            db.set_title(g, owner, aid)
            if aid is None:
                return "ach", arg, "🏅 已取下稱號。", []
            a = content.achievements[aid]
            return "ach", a["category"], f"🏅 裝備了稱號「{a['emoji']} {a['name']}」！", []

        raise TownError("這個按鈕已經失效了，請重新輸入 `/小鎮`。")

    def _is_activity_guild(self, g):
        return int(g) in self.activity_guilds

    def _redpacket_action(self, action, g, owner, arg, now):
        """期間活動畫面與紅包活動的按鈕（跟活躍系統是否開放無關）。"""
        if action == "event":
            return "event", None, None, []
        ev = ev_svc.current_event(self.content, now) if self._is_activity_guild(g) else None
        if ev is None or ev["type"] != "redpacket":
            raise TownError("這期活動已經結束了，請重新打開小鎮。")
        rp = self.act.redpacket
        if action == "rpstart":
            r = rp.start(g, owner, ev, now)
            return "event", None, f"🧧 花了 {r['cost']:,} 風幣開始生產紅包，<t:{r['ready_at']}:R> 完成。", []
        if action == "rpharvest":
            got = rp.harvest(g, owner, ev, now)
            return "event", None, "🧺 收到 " + "、".join(
                f"🧧{svc.item_info(self.content, i)['name']} ×{n}" for i, n in got.items()) + "，打開看看手氣吧！", []
        if action == "rpnotify":
            on = rp.toggle_notify(g, owner, ev)
            return "event", None, ("🔔 已開啟紅包通知，做好時會私訊你。\n-# 記得開啟這個伺服器的私訊，否則收不到通知。" if on
                                   else "🔕 已關閉紅包通知。一般場地的通知不受影響。"), []
        if action == "rpup":
            lv = rp.upgrade(g, owner, ev, now)
            return "event", None, (f"⬆️ 特別場地升到 Lv{lv['level']}！之後每次生產 {fmt_duration(lv['hours'] * svc.HOUR)}。"), []
        how, _, page = (arg or "one").partition("_")   # one / all，加上 _bag = 從背包開的
        r = rp.open(g, owner, ev, now, everything=how == "all")
        text = f"🧧 打開 {len(r['rolls'])} 個紅包，得到 **{r['gained']:,} 風點**！"
        if len(r["rolls"]) > 1:
            text += f"手氣最好的一個有 {max(x['points'] for x in r['rolls']):,} 點。"
        return ("bag" if page == "bag" else "event"), None, text + f"目前共 {r['points']:,} 風點。", self._big_packet_announces(g, owner, r["rolls"])

    def _big_packet_announces(self, g, owner, rolls):
        """基值（還沒乘金色、彩虹倍率）達到 announce_points 的紅包要公告；一次開到好幾個合併成一則。"""
        big = [x for x in rolls if x["base"] >= self.content.events["redpacket"]["announce_points"]]
        if not big:
            return []
        name = self.db.snapshot(g, owner)["player"]["name"]
        parts = [f"{svc.item_info(self.content, x['item_id'])['name']} **{x['points']:,} 風點**"
                 + (f"（{x['base']} × {x['points'] // x['base']}）" if x["points"] != x["base"] else "") for x in big[:5]]
        more = f"等 {len(big)} 個" if len(big) > 5 else ""
        return [f"🧧 恭喜 **{name}** 手氣爆棚，開出了{'、'.join(parts)}{more}！"]

    def _activity_action(self, action, g, owner, arg, now, name):
        """活躍系統與公共設施的按鈕。"""
        if not self._is_activity_guild(g):
            raise TownError("這個伺服器沒有開放活躍系統。")
        if not svc.activity_open(self.content):
            raise TownError(self.content.activity.get("closed_text", "活躍系統準備中，敬請期待！"))
        if action == "evdonate":
            ev = ev_svc.current_event(self.content, now)
            if ev is None or ev["type"] != "facility":
                raise TownError("這期活動已經結束了，請重新打開活動畫面。")
            r = self.act.donate(g, owner, ev, arg, now)
            gave = "、".join(f"{svc.item_info(self.content, i)['emoji']}{svc.item_info(self.content, i)['name']} ×{n}"
                             for i, n in r["item_ids"].items())
            text = f"🏛️ 捐給「{r['building']}」：{gave}（貢獻 +{r['value']:,}）"
            text += f"\n🎁 活躍點數 +{r['points']}" if r["points"] else "\n-# 今天的活動點數已經拿滿了，捐獻還是會算進貢獻。"
            announces = []
            if r["completed"]:
                done_text = self._facility_done_text(r["completed"])
                mine = next((p for p in r["completed"]["payouts"] if p[0] == str(owner)), None)
                text += f"\n🎉 你捐了最後一個，「{r['completed']['building']}」蓋好了！"
                if mine and mine[3]:
                    text += f"你拿到 **{mine[3]:,} 風幣**。"
                announces.append(done_text)
            return "event", None, text, announces
        if action == "activity":
            return "activity", None, None, []
        prize_id = int(arg) if arg and arg.isdigit() else None
        if prize_id is None:
            raise TownError("這個按鈕已經失效了，請重新打開活躍畫面。")
        if action == "actpick":
            self.act.check_redeem(g, owner, prize_id, now)
            return "activity", prize_id, None, []
        # actredeem：第二次按，真的兌換
        r = self.act.redeem(g, owner, prize_id, name or str(owner), now)
        p = r["prize"]
        emoji = self._prize_emoji_text(p["emoji"])
        text = (f"🎁 兌換成功：{emoji}**{p['name']}**！扣了 {p['cost']} 點，剩下 {r['points']} 點。"
                f"\n已記錄你的伺服器暱稱「{name}」，管理員發放後會私訊通知你。")
        announce = f"🎁 <@{owner}> 用活躍點數兌換了{emoji}**{p['name']}**！本月還剩 {r['remaining']} 個。"
        return "activity", None, text, [announce]

    # ---------- 自訂 emoji ----------

    def _prize_emoji(self, raw):
        """獎品的 emoji：自訂 emoji 已經不能用（被刪掉、bot 不在那個伺服器）就換成預設的 🎁。"""
        default = self.content.activity["default_emoji"]
        if not raw:
            return default
        pe = discord.PartialEmoji.from_str(raw)
        if pe.id is None:
            return raw
        bot = getattr(self, "bot", None)
        if bot is None or bot.get_emoji(pe.id) is None:
            return default
        return pe

    def _prize_emoji_text(self, raw):
        return str(self._prize_emoji(raw))

    # ==========================================
    # 🖼️ 畫面
    # ==========================================

    def render(self, page, g, owner, now, arg=None, notice=None):
        snap = self.db.snapshot(g, owner)
        if page == "home" and svc.is_newcomer(snap["player"], snap["plots"]):
            # 新玩家先回答要不要開通知，再選職業，選完才進首頁
            page, arg = ("hall" if snap["player"]["notify_asked"] else "notifyask"), None
        renderer = {
            "home": self._render_home, "farm": self._render_farm, "plant": self._render_plant,
            "hall": self._render_hall, "jobpick": self._render_jobpick, "shop": self._render_shop, "rank": self._render_rank,
            "quest": self._render_quest, "ach": self._render_ach, "visit": self._render_visit,
            "workshop": self._render_workshop, "trader": self._render_trader,
            "event": self._render_event, "activity": self._render_activity,
            "bag": self._render_bag, "fest": self._render_festival, "notifyask": self._render_notifyask,
        }[page]
        embed, items = renderer(snap, g, owner, now, arg)
        if notice:
            embed.description = f"{notice}\n\n{embed.description or ''}".strip()
        space_out(embed, keep_header=page in ("home", "visit"))
        view = discord.ui.View(timeout=None)
        for item in items:
            view.add_item(item)
        return embed, view

    def _btn(self, action, owner, arg=None, **kw):
        return TownButton(action, owner, arg, **kw)

    def _back(self, owner, row=4):
        return self._btn("home", owner, label="返回", emoji="⬅️", row=row)

    def _words(self, snap):
        return svc.words(self.content, svc.player_job(snap["player"]))

    def _tier_tag(self, tier):
        """升級過的格子才顯示等級標籤。"""
        t = svc.plot_tier(self.content, tier)
        return f" {t['emoji']}{t['name']}" if tier > 1 else ""

    def _plot_line(self, slot, plot, now, plot_count, w, tier=1):
        if slot > plot_count:
            price = svc.next_plot_price(self.content, plot_count) if slot == plot_count + 1 else None
            return f"`{slot}` 🔒 未解鎖" + (f"（商店 {price:,} 風幣）" if price else "")
        if not plot:
            return f"`{slot}` 🟫 {w['empty']}{self._tier_tag(tier)}"
        crop = self.content.crops[plot["crop_id"]]
        state, nxt = svc.plot_state(self.content, plot, now)
        name = f"{crop['emoji']} {crop['name']}{self._tier_tag(tier)}"
        tags = (f" {w['water_emoji']}" if plot["watered_by"] else "") + (f" {w['pest_emoji']}{w['pest']}" if svc.has_pest(plot, now) else "")
        if state == svc.GROWING:
            return f"`{slot}` {name} — <t:{nxt}:R> {w['ready']}{tags}"
        mut = self.content.mutations[svc.effective_mutation(self.content, plot, now)]
        label = f" {mut['emoji']}**{mut['label']}**" if mut["label"] else ""
        if state == svc.FRESH:
            return f"`{slot}` {name}{label} — ✅ 可{w['harvest']}（<t:{nxt}:R> {w['overripe']}）{tags}"
        if state == svc.OVERRIPE:
            return f"`{slot}` {name}{label} — 🟡 {w['overripe']}，只能賣一半（<t:{nxt}:R> {w['withered']}）{tags}"
        return f"`{slot}` {name} — {w['withered_emoji']} {w['withered']}了，請清除"

    def _plot_lines(self, snap, now):
        p = snap["player"]
        w = self._words(snap)
        return "\n".join(self._plot_line(s, snap["plots"].get(s), now, p["plot_count"], w, snap["tiers"].get(s, 1))
                         for s in range(1, self.max_plots + 1))

    def _workshop_line(self, snap, now):
        n = snap["player"]["workshop_slots"]
        if not n:
            return "尚未解鎖，按「🏭 工坊」看看"
        ws = snap["workshop"].values()
        done = sum(1 for r in ws if now >= r["ready_at"])
        busy = [r["ready_at"] for r in ws if now < r["ready_at"]]
        parts = []
        if done:
            parts.append(f"✅ {done} 個做好了，可以領取")
        if busy:
            parts.append(f"⏳ {len(busy)} 個製作中（最快 <t:{min(busy)}:R>）")
        if n - len(snap["workshop"]):
            parts.append(f"🟫 {n - len(snap['workshop'])} 個空閒")
        return " · ".join(parts)

    def _render_home(self, snap, g, owner, now, arg):
        p, w = snap["player"], self._words(snap)
        checked = p["last_checkin"] == svc.day_key(now)
        title = self.content.achievements.get(p.get("title") or "")
        e = discord.Embed(title=f"🏡 {p['name']} 的小鎮" + (f" 〔{title['emoji']}{title['name']}〕" if title else ""),
                          color=GREEN)
        if p["job"] is None:
            lines = ["🏛️ **鎮公所開張了！** 你可以免費選一次職業，選之前照常當農夫。"]
            if snap["ore_comp"]:
                lines.append(f"⛏️ 共用礦坑已移除，你的礦石換成了 **{snap['ore_comp']:,} 風幣**，已經放進錢包。")
            e.description = "\n".join(lines)
        e.add_field(name="💰 風幣", value=f"{p['gold']:,}")
        e.add_field(name="📅 簽到", value=f"累計 {p['checkin_total']} 天" + (" · 今天已簽" if checked else ""))
        e.add_field(name="❤️ 人氣", value=str(p["likes"]))
        e.add_field(name=f"{w['icon']} {w['plot']} · {svc.job_label(self.content, svc.player_job(p))}",
                    value=self._plot_lines(snap, now), inline=False)
        e.add_field(name="🏭 工坊", value=self._workshop_line(snap, now), inline=False)
        # 期間活動只在 activity_guild_id 的伺服器；紅包活動的特別場地狀態也顯示在首頁
        ev = ev_svc.current_event(self.content, now) if self._is_activity_guild(g) else None
        ev_ready = False
        if ev and ev["type"] == "redpacket":
            st = self.act.redpacket.state(g, owner, ev, now)
            look, held = self._packet_look(snap), sum(st["packets"].values())
            ev_ready = held > 0 or (st["ready_at"] is not None and st["ready_at"] <= now)
            e.add_field(name=f"{ev['emoji']} 特別場地 · {look['emoji']}{look['name']}", inline=False,
                        value=f"Lv{st['level']} — {self._packet_status(st, ev, now)}"
                              + (f"\n🎒 有 {held} 個紅包可以打開" if held else ""))
        self._add_festival_field(e, g, now)
        e.set_footer(text="朋友可以用最下排按鈕幫忙 · 每天 00:00（台灣時間）換日")
        # 有東西可以收的地方按鈕變綠色
        def go(flag):
            return discord.ButtonStyle.success if flag else discord.ButtonStyle.secondary
        farm_ready = any(svc.plot_state(self.content, plot, now)[0] in (svc.FRESH, svc.OVERRIPE)
                         for plot in snap["plots"].values() if plot)
        ws_ready = any(now >= r["ready_at"] for r in snap["workshop"].values())
        items = [
            self._btn("checkin", owner, label="已簽到" if checked else "簽到", emoji="📅",
                      style=discord.ButtonStyle.success, disabled=checked, row=0),
            self._btn("farm", owner, label=w["plot"], emoji=w["icon"], style=go(farm_ready), row=0),
            self._btn("workshop", owner, label="工坊", emoji="🏭", style=go(ws_ready), row=0),
            self._btn("hall", owner, label="鎮公所", emoji="🏛️",
                      style=discord.ButtonStyle.success if p["job"] is None else discord.ButtonStyle.secondary, row=0),
            self._btn("quest", owner, label="任務牆", emoji="📜", style=discord.ButtonStyle.primary, row=0),
            self._btn("bag", owner, label="背包", emoji="🎒", row=1),
            self._btn("shop", owner, label="商店", emoji="🏪", row=1),
            self._btn("trader", owner, label="貿易商", emoji="🧳", row=1),
            self._btn("fest", owner, label="全服慶典", emoji="🎆", row=1),
        ]
        records = [self._btn("ach", owner, label="成就", emoji="🏅", row=2),
                   self._btn("rank", owner, "assets", label="排行榜", emoji="🏆", row=2)]
        row = 2
        if self._is_activity_guild(g):
            is_open = svc.activity_open(self.content)
            if ev:
                items.append(self._btn("event", owner, label=self._event_title(ev), emoji=ev["emoji"], style=go(ev_ready), row=row))
            else:
                items.append(self._btn("event", owner, label="活動準備中", emoji="🎪", disabled=True, row=row))
            items.append(self._btn("activity", owner, label="活躍" if is_open else "活躍準備中", emoji="🎁",
                                   disabled=not is_open, row=row))
            items += records
            row += 1
        else:  # 沒有活動那一排，成就和排行榜跟重新整理同一排
            items += records
        visitor_row = row + 1
        items += [
            self._btn("refresh", owner, label="重新整理", emoji="🔄", row=row),
            self._btn("notify", owner, label=NOTIFY_LABELS.get(p.get("notify"), NOTIFY_LABELS["off"]),
                      emoji="🔕" if p.get("notify", "off") == "off" else "🔔", row=row),
            self._btn("visitpick", owner, label="拜訪", emoji="🏘️", row=row),
            self._btn("water", owner, label=f"幫忙{w['water']}", emoji=w["water_emoji"], style=discord.ButtonStyle.primary, row=visitor_row),
            self._btn("pest", owner, "home", label=w["pest_fix"], emoji=w["pest_emoji"], style=discord.ButtonStyle.primary, row=visitor_row),
            self._btn("like", owner, label="按讚", emoji="❤️", style=discord.ButtonStyle.primary, row=visitor_row),
        ]
        return e, items

    def _render_event(self, snap, g, owner, now, arg):
        """期間活動畫面：紅包或公共設施。"""
        p = snap["player"]
        ev = ev_svc.current_event(self.content, now) if self._is_activity_guild(g) else None
        if ev is None:
            e = discord.Embed(title="🎪 期間活動", color=PURPLE, description="目前沒有進行中的活動，下一期活動準備中。")
            return e, [self._back(owner, row=0)]
        if ev["type"] == "redpacket":
            return self._render_redpacket(snap, g, owner, now, ev)
        st = self.act.facility(g, owner, ev, now)
        fac = st["facility"]
        mult = self.content.events["facility"]["reward_mult"]
        emoji = ev_svc.building_emoji(self.content, fac["building"])
        e = discord.Embed(title=f"{ev['emoji']} {ev['name']}：{emoji} {fac['building']}", color=PURPLE,
                          description=("全伺服器一起把物品湊齊，設施就蓋好了！"
                                       + (f"蓋好後依貢獻發風幣（貢獻 × {mult}），" if mult else "")
                                       + f"下一座馬上開工。\n這期已經蓋好 **{st['built']}** 座 · 活動 <t:{ev['end_at']}:R> 結束"))
        items = []
        per = self.content.events["facility"]["per_click"]
        fields = {}   # 每種職業一欄：產物和加工品
        for req in fac["requirements"]:
            kind, job = req["slot"].split("_", 1)
            lab = ev_svc.requirement_label(self.content, req["match"])
            have = ev_svc.donation_have(self.content, req["match"], st["inventory"])
            full = req["donated"] >= req["qty"]
            state = "✅ 湊齊了" if full else f"你有 {have} 個可以捐"
            fields.setdefault(job, []).append(
                f"{lab['emoji']} **{lab['name']}** {req['donated']}/{req['qty']} · {state}"
                + (f"\n{progress_bar(req['donated'], req['qty'])}" if req["qty"] > 1 else ""))
            items.append(self._btn("evdonate", owner, req["slot"], label=f"捐 {per} 個{lab['name']}", emoji=lab["emoji"],
                                   style=discord.ButtonStyle.success, disabled=full or have < 1,
                                   row=0 if kind == "crop" else 1))
        for job, lines in fields.items():
            e.add_field(name=svc.job_label(self.content, job), value="\n".join(lines), inline=False)
        top = "\n".join(f"{MEDALS[i]} {name or f'<@{uid}>'} — 貢獻 {v:,}" for i, (uid, name, v) in enumerate(st["top"]))
        e.add_field(name="🏆 貢獻前 3 名", value=top or "還沒有人捐獻，搶頭香吧！", inline=False)
        cap = self.content.activity["points"]["event"]["daily"]
        mine = st["mine"]
        e.add_field(name="🙋 你的貢獻",
                    value=(f"貢獻 {mine:,}" + (f"（蓋好可拿約 {ev_svc.facility_reward(self.content, mine):,} 風幣）" if mult else "")
                           + f"\n🎁 今天的活動點數 {st['event_points']}/{cap}"), inline=False)
        e.set_footer(text=f"💰 {p['gold']:,} 風幣 · 誰捐都可以，不限自己的職業 · 過熟和突變的產物不能捐")
        items += [
            self._btn("event", owner, label="重新整理", emoji="🔄", row=2),
            self._btn("activity", owner, label="活躍", emoji="🎁", row=2),
            self._back(owner, row=2),
        ]
        return e, items

    @staticmethod
    def _event_title(ev):
        return f"限定活動－{ev['name']}"

    def _packet_look(self, snap):
        """特別場地的外觀 {name, emoji}，依職業。"""
        return self.content.events["redpacket"]["jobs"][svc.player_job(snap["player"])]

    def _packet_late(self, st, ev, now):
        """場地空著，但活動結束前來不及再做一次。"""
        hours = ev_svc.packet_level(self.content, st["level"])["hours"]
        return st["ready_at"] is None and now + int(hours * svc.HOUR) > ev["end_at"]

    def _packet_status(self, st, ev, now):
        if st["ready_at"] is not None:
            return "✅ 紅包做好了，快收起來！" if st["ready_at"] <= now else f"⏳ <t:{st['ready_at']}:R> 完成"
        return "🏁 活動結束前來不及再做一次了" if self._packet_late(st, ev, now) else "🟫 空著，可以開始生產"

    def _render_redpacket(self, snap, g, owner, now, ev):
        p, cfg = snap["player"], self.content.events["redpacket"]
        st = self.act.redpacket.state(g, owner, ev, now)
        look = self._packet_look(snap)
        lv, nxt = ev_svc.packet_level(self.content, st["level"]), ev_svc.packet_level(self.content, st["level"] + 1)
        cost, held = cfg["plant_cost"], sum(st["packets"].values())
        e = discord.Embed(title=f"{ev['emoji']} {self._event_title(ev)}", color=discord.Color.red(),
                          description=(f"花 {cost:,} 風幣生產紅包，打開得到風點，比誰開得多、手氣好！\n"
                                       f"📅 活動日期：**{ev_svc.event_dates(ev)}**（<t:{ev['end_at']}:R> 結束）\n前三名獲得限定稱號。"))
        ready = st["ready_at"] is not None and st["ready_at"] <= now
        late = self._packet_late(st, ev, now)
        line = f"{self._packet_status(st, ev, now)}\nLv{lv['level']} · 每次 {fmt_duration(lv['hours'] * svc.HOUR)}"
        if nxt:
            line += (f"\n下一級：每次 {fmt_duration(nxt['hours'] * svc.HOUR)}"
                     f"（{nxt['price']:,} 風幣）")
        if st["notify"] == NOTIFY_FAILED:
            line += "\n⚠️ 私訊失敗，紅包通知已關閉。請開啟伺服器私訊後再按「🔕 紅包通知」打開。"
        e.add_field(name=f"{look['emoji']} 特別場地 · {look['name']}", value=line, inline=False)
        packets = "、".join(f"{svc.item_info(self.content, i)['name']} ×{n}" for i, n in st["packets"].items()) or "沒有"
        e.add_field(name="🙋 你的成績", inline=False,
                    value=(f"**{st['points']:,}** 風點 · " + (f"第 {st['rank']} 名" if st["rank"] else "還沒上榜")
                           + f" · 已開 {st['opened']} 個\n🎒 背包裡的紅包：{packets}"))
        names = [self.content.achievements[a]["name"] for a in ev["titles"]]
        e.add_field(name="🏅 前三名稱號", value="　".join(f"{MEDALS[i]}【{n}】" for i, n in enumerate(names)), inline=False)
        self._add_festival_field(e, g, now)
        e.set_footer(text=f"💰 {p['gold']:,} 風幣 · 金色紅包 3 倍、彩虹紅包 8 倍 · 活動結束時沒開的會自動打開")
        first = (self._btn("rpharvest", owner, label="收紅包", emoji="🧺", style=discord.ButtonStyle.success, row=0) if ready else
                 self._btn("rpstart", owner, label=f"生產紅包 {cost:,} 風幣", emoji=look["emoji"], style=discord.ButtonStyle.primary,
                           disabled=st["ready_at"] is not None or late or p["gold"] < cost, row=0))
        items = [first]
        if nxt:
            items.append(self._btn("rpup", owner, label=f"升到 Lv{nxt['level']}（{nxt['price']:,} 風幣）", emoji="⬆️",
                                   disabled=p["gold"] < nxt["price"], row=0))
        items += self._open_packet_buttons(owner, held, "", 1)
        notify_on = st["notify"] == NOTIFY_ON
        items += [self._btn("event", owner, label="重新整理", emoji="🔄", row=2),
                  self._btn("rpnotify", owner, label=f"紅包通知：{'開' if notify_on else '關'}",
                            emoji="🔔" if notify_on else "🔕", row=2),
                  self._btn("rank", owner, "packet", label="排行榜", emoji="🏆", row=2),
                  self._back(owner, row=2)]
        return e, items

    def _open_packet_buttons(self, owner, held, suffix, row):
        return [self._btn("rpopen", owner, "one" + suffix, label="開 1 個紅包", emoji="🧧",
                          style=discord.ButtonStyle.danger, disabled=held < 1, row=row),
                self._btn("rpopen", owner, "all" + suffix, label=f"全部打開（{held}）", emoji="🧧",
                          style=discord.ButtonStyle.danger, disabled=held < 1, row=row)]

    def _add_festival_field(self, e, g, now):
        """進行中的慶典縮成一行，只列名稱和結束時間；效果說明在慶典頁。"""
        info = self.content.festivals["festivals"]
        active = [(f, f["ends_at"]) for f in svc.special_festivals(self.content, now)]
        active += [(info[f], end) for f, end in self.db.festivals(g, now).items() if f in info]
        fests = [f"{f['emoji']} {f['name']}（<t:{end}:R>結束）" for f, end in active]
        if fests:
            e.add_field(name="🎆 全服慶典", value=" · ".join(fests), inline=False)

    def _render_festival(self, snap, g, owner, now, arg):
        """全服慶典。arg 是等待確認的慶典 id。"""
        p, cfg, active = snap["player"], self.content.festivals, self.db.festivals(g, now)
        e = discord.Embed(title="🎆 全服慶典", color=PURPLE,
                          description=("花風幣施放慶典，全伺服器一起享受！\n"
                                       f"同一種可以累積，最多 {cfg['max_days']} 天；不同慶典可以同時進行。"))
        items = []
        for f in svc.special_festivals(self.content, now):
            e.add_field(name=f"{f['emoji']} {f['name']}（限時）", value=f"{f['desc']}\n🟢 進行中，<t:{f['ends_at']}:R> 結束", inline=False)
        for fid, f in cfg["festivals"].items():
            end = active.get(fid)
            full = svc.festival_end(self.content, fid, end, now) is None
            state = f"🟢 進行中，<t:{end}:R> 結束" + ("（已接近上限，暫時不能再加）" if full else "") if end else "⚪ 沒有進行"
            e.add_field(name=f"{f['emoji']} {f['name']}", value=f"{f['desc']}\n💰 {f['price']:,} 風幣 · {f['days']} 天\n{state}", inline=False)
            blocked = full or p["gold"] < f["price"]
            if arg == fid:
                items.append(self._btn("festgo", owner, fid, label=f"確定花 {f['price']:,} 施放{f['name']}？", emoji="⚠️",
                                       style=discord.ButtonStyle.danger, disabled=blocked, row=0))
            else:
                items.append(self._btn("festpick", owner, fid, label=f"{'延長' if end else '施放'}{f['name']}", emoji=f["emoji"],
                                       style=discord.ButtonStyle.primary, disabled=blocked, row=0))
        e.set_footer(text=f"💰 你有 {p['gold']:,} 風幣 · 施放後會在公告頻道公告")
        items.append(self._back(owner, row=1))
        return e, items

    def _render_activity(self, snap, g, owner, now, arg):
        """活躍點數與虛寶兌換。arg 是等待確認的獎品 id。"""
        if not self._is_activity_guild(g):
            e = discord.Embed(title="🎁 活躍", color=PURPLE, description="這個伺服器沒有開放活躍系統。")
            return e, [self._back(owner, row=0)]
        if not svc.activity_open(self.content):
            e = discord.Embed(title="🎁 活躍", color=PURPLE, description=self.content.activity.get("closed_text"))
            return e, [self._back(owner, row=0)]
        st = self.act.status(g, owner, now)
        cfg = self.content.activity["points"]
        e = discord.Embed(title="🎁 活躍點數與楓之谷虛寶", color=PURPLE,
                          description=(f"本月活躍點數：**{st['points']:,}** 點（<t:{svc.next_month_start(now)}:R> 歸零）"))
        daily = "　".join(f"{c['emoji']} {c['name']} {st['daily'].get(k, 0)}/{c['daily']}" for k, c in cfg.items())
        total = sum(st["daily"].values())
        e.add_field(name=f"📊 今天已拿 {total}/{sum(c['daily'] for c in cfg.values())} 點", value=daily, inline=False)
        lines, items = [], []
        for i, p in enumerate(st["prizes"]):
            emoji = self._prize_emoji(p["emoji"])
            done_today = p["id"] in st["today"]
            tag = " · ✅ 今天已兌換" if done_today else (" · ❌ 本月已換完" if p["remaining"] <= 0 else "")
            lines.append(f"{emoji} **{p['name']}** — {p['cost']} 點 · 本月剩 {p['remaining']}/{p['monthly_qty']} 個{tag}")
            row = i // 5
            if arg == p["id"]:
                items.append(self._btn("actredeem", owner, str(p["id"]), label=f"確定兌換{p['name']}？", emoji="⚠️",
                                       style=discord.ButtonStyle.danger, row=row))
            else:
                ok = not done_today and p["remaining"] > 0 and st["points"] >= p["cost"]
                items.append(self._btn("actpick", owner, str(p["id"]), label=f"{p['name']} {p['cost']}點", emoji=emoji,
                                       style=discord.ButtonStyle.primary, disabled=not ok, row=row))
        e.add_field(name="🎁 本月獎品", value="\n".join(lines) or "目前沒有獎品。", inline=False)
        if st["history"]:
            hist = [f"<t:{h['created_at']}:d> {self._prize_emoji_text(h['emoji'])}{h['name']} — "
                    + ("✅ 已發放" if h["delivered_at"] else "⏳ 等待管理員發放") for h in st["history"]]
            e.add_field(name="📜 我的兌換紀錄", value="\n".join(hist), inline=False)
        if arg is not None:
            e.add_field(name="⚠️ 確認兌換", value="再按一次紅色按鈕才會扣點數。會記錄你現在的伺服器暱稱，請確認已經改成楓之谷角色名稱。",
                        inline=False)
        e.set_footer(text="每個獎品每人每天可兌換 1 次 · 每月 1 號補貨、點數歸零 · 兌換時會記錄你的伺服器暱稱，請先改成楓之谷角色名稱")
        ev = ev_svc.current_event(self.content, now)
        items += [
            self._btn("activity", owner, label="重新整理", emoji="🔄", row=2),
            self._btn("event", owner, label=ev["name"] if ev else "活動準備中", emoji=ev["emoji"] if ev else "🎪",
                      disabled=ev is None, row=2),
            self._back(owner, row=2),
        ]
        return e, items

    def _render_visit(self, snap, g, owner, now, arg):
        """拜訪別人的小鎮：同樣的首頁畫面，只有訪客按鈕和重新整理。按鈕的 arg 都是 visit，結果會更新這則訊息。"""
        e, _ = self._render_home(snap, g, owner, now, arg)
        e.description = None  # 選職業與礦石補償的提示只給本人看
        w = self._words(snap)
        e.set_footer(text="你正在拜訪這座小鎮，只有你看得到這則訊息 · 每天 00:00（台灣時間）換日")
        items = [
            self._btn("water", owner, "visit", label=f"幫忙{w['water']}", emoji=w["water_emoji"], style=discord.ButtonStyle.primary, row=0),
            self._btn("pest", owner, "visit", label=w["pest_fix"], emoji=w["pest_emoji"], style=discord.ButtonStyle.primary, row=0),
            self._btn("like", owner, "visit", label="按讚", emoji="❤️", style=discord.ButtonStyle.primary, row=0),
            self._btn("visit", owner, label="重新整理", emoji="🔄", row=0),
            TownUserSelect(placeholder="🏘️ 換去拜訪別人", row=1),
        ]
        return e, items

    def _render_farm(self, snap, g, owner, now, arg):
        p, w = snap["player"], self._words(snap)
        e = discord.Embed(title=f"{w['icon']} {p['name']} 的{w['plot']}", color=GREEN,
                          description=self._plot_lines(snap, now))
        e.set_footer(text=f"💰 {p['gold']:,} 風幣 · {w['ready']}後放太久會{w['overripe']}、{w['withered']}；{w['pest']}沒處理會降價且稀有變異失效")
        items, any_ready, any_wither, any_pest = [], False, False, False
        for slot in range(1, p["plot_count"] + 1):
            row = (slot - 1) // 3  # 一排最多 5 顆按鈕，6 格分成兩排
            plot = snap["plots"].get(slot)
            if not plot:
                items.append(self._btn("plantpick", owner, str(slot), label=f"{w['plant']}第 {slot} 格", emoji=w["plant_emoji"],
                                       style=discord.ButtonStyle.success, row=row))
                continue
            state, _ = svc.plot_state(self.content, plot, now)
            any_pest |= svc.has_pest(plot, now)
            if state in (svc.FRESH, svc.OVERRIPE):
                any_ready = True
                items.append(self._btn("harvest", owner, str(slot), label=f"{w['harvest']}第 {slot} 格", emoji=w["harvest_emoji"],
                                       style=discord.ButtonStyle.primary, row=row))
            elif state == svc.WITHERED:
                any_wither = True
                items.append(self._btn("plantpick", owner, str(slot), label=f"第 {slot} 格{w['withered']}", emoji=w["withered_emoji"],
                                       disabled=True, row=row))
            else:
                items.append(self._btn("plantpick", owner, str(slot), label=f"第 {slot} 格{w['growing']}", emoji="⏳",
                                       disabled=True, row=row))
        any_empty = any(not snap["plots"].get(s) for s in range(1, p["plot_count"] + 1))
        items += [
            self._btn("plantpick", owner, "all", label=f"一鍵{w['plant']}", emoji=w["plant_emoji"],
                      style=discord.ButtonStyle.success, disabled=not any_empty, row=2),
            self._btn("harvestall", owner, label=f"全部{w['harvest']}", emoji=w["harvest_emoji"], disabled=not any_ready, row=2),
            self._btn("pest", owner, "farm", label=w["pest_fix"], emoji=w["pest_emoji"], disabled=not any_pest, row=2),
            self._btn("clearwither", owner, label=f"清除{w['withered']}", emoji=w["withered_emoji"], disabled=not any_wither, row=2),
            self._btn("farm", owner, label="重新整理", emoji="🔄", row=3),
            self._back(owner, row=3),
        ]
        return e, items

    def _render_plant(self, snap, g, owner, now, arg):
        p, w = snap["player"], self._words(snap)
        crops = svc.job_crops(self.content, svc.player_job(p))
        held = {cid: 0 for cid in crops}
        for item_id, qty in self.db.inventory_map(g, owner).items():
            kind, _, rest = item_id.partition(":")
            cid = rest.split(":")[0]
            if kind == "crop" and cid in held:
                held[cid] += qty
        lines = [f"{c['emoji']} **{c['name']}** — {w['seed']} {c['seed_price']} 風幣 · {fmt_duration(c['grow_hours'] * svc.HOUR)} · 賣 {c['sell_price']} 風幣 · 🎒 背包 {held[cid]} 個"
                 for cid, c in crops.items()]
        if arg == "all":
            empty = [s for s in range(1, p["plot_count"] + 1) if not snap["plots"].get(s)]
            n = len(empty)
            title = f"{w['plant_emoji']} 一鍵{w['plant']}：剩下 {n} 格{w['empty']}（第 {'、'.join(map(str, empty))} 格）要{w['plant']}什麼？"
            options = [discord.SelectOption(
                label=f"{c['name']}（{n} 格共 {c['seed_price'] * n:,} 風幣）", value=cid, emoji=c["emoji"],
                description=f"每格 {c['seed_price']} 風幣 · {fmt_duration(c['grow_hours'] * svc.HOUR)}{w['ready']} · 賣 {c['sell_price']} 風幣 · 背包 {held[cid]} 個")
                for cid, c in crops.items()]
        else:
            title = f"{w['plant_emoji']} 第 {arg} 格要{w['plant']}什麼？"
            options = [discord.SelectOption(label=f"{c['name']}（{c['seed_price']} 風幣）", value=cid, emoji=c["emoji"],
                                            description=f"{fmt_duration(c['grow_hours'] * svc.HOUR)}{w['ready']} · 賣 {c['sell_price']} 風幣 · 背包 {held[cid]} 個")
                       for cid, c in crops.items()]
        e = discord.Embed(title=title, color=GREEN, description="\n".join(lines))
        footer = f"💰 你有 {p['gold']:,} 風幣 · 時間短的每小時賺比較多，時間長的適合過夜"
        if arg == "all":
            footer += " · 風幣不夠時從小號的格子開始種"
        e.set_footer(text=footer)
        return e, [
            TownSelect("plant", owner, arg, options=options, placeholder=f"選擇要{w['plant']}的{w['product']}", row=0),
            self._btn("farm", owner, label=f"返回{w['plot']}", emoji="⬅️", row=1),
        ]

    def _render_notifyask(self, snap, g, owner, now, arg):
        """新玩家第一次開小鎮：先問要不要開私訊通知（還沒選職業，所以用不分職業的說法）。"""
        e = discord.Embed(title="🔔 要開啟私訊通知嗎？", color=GREEN)
        e.description = "場地可以收成、快要過期，或工坊做好時，bot 會私訊提醒你。之後隨時可以在小鎮首頁更改。"
        e.add_field(name="🔔 每格都通知", value="每一格可以收成時都私訊", inline=False)
        e.add_field(name="🔔 全部好了再通知", value="所有使用中的格子都可以收成時，才私訊一次", inline=False)
        e.set_footer(text="開啟通知需要允許這個伺服器的私訊")
        return e, [
            self._btn("notifyset", owner, "each", label="每格都通知", emoji="🔔", style=discord.ButtonStyle.success, row=0),
            self._btn("notifyset", owner, "all", label="全部好了再通知", emoji="🔔", style=discord.ButtonStyle.success, row=0),
            self._btn("notifyset", owner, "off", label="先不用", emoji="🔕", row=0),
        ]

    def _render_hall(self, snap, g, owner, now, arg):
        """鎮公所：職業介紹與轉職。新玩家第一次開小鎮也是先看到這裡。"""
        p, plots = snap["player"], snap["plots"]
        first, cur = p["job"] is None, svc.player_job(p)
        change = self.content.job_change
        e = discord.Embed(title="🏛️ 鎮公所", color=PURPLE)
        rules = f"轉職要 **{change['price']:,} 風幣**，之後 {change['cooldown_days']} 天內不能再轉。格子數量與等級、工具、工坊都會保留。"
        blockers = svc.job_blockers(self.content, p, plots, now)
        if first:
            e.description = f"選一個職業吧！**第一次免費**，四種職業賺得差不多，挑喜歡的節奏就好。\n之後{rules}"
        else:
            e.description = f"目前職業：**{svc.job_label(self.content, cur)}**\n{rules}"
        for job, info in self.content.jobs.items():
            crops = " ".join(c["emoji"] for c in svc.job_crops(self.content, job).values())
            mark = " ✅ 目前" if job == cur and not first else ""
            e.add_field(name=f"{info['emoji']} {info['name']}{mark}", value=f"{info['desc']}\n{crops}", inline=False)
        if blockers:
            head = "⚠️ 選農夫以外的職業前" if first else "⚠️ 現在還不能轉職"
            e.add_field(name=head, value="\n".join(f"・{b}" for b in blockers), inline=False)
        e.set_footer(text=f"💰 你有 {p['gold']:,} 風幣")
        items = []
        for job, info in self.content.jobs.items():
            blocked = bool(blockers) and not (first and job == svc.DEFAULT_JOB)
            items.append(self._btn("jobpick", owner, job, label=info["name"], emoji=info["emoji"],
                                   style=discord.ButtonStyle.primary, row=0,
                                   disabled=blocked or (not first and job == cur)))
        if not svc.is_newcomer(p, plots):
            items.append(self._back(owner, row=1))
        return e, items

    def _render_jobpick(self, snap, g, owner, now, job):
        """選職業／轉職的確認頁，按下確認才真的改。"""
        p = snap["player"]
        first, w, nw = p["job"] is None, self._words(snap), svc.words(self.content, job)
        change, label = self.content.job_change, svc.job_label(self.content, job)
        e = discord.Embed(title=f"要{'當' if first else '轉職成 '}{label}嗎？", color=PURPLE)
        lines = [self.content.jobs[job]["desc"]]
        if first:
            lines.append(f"這次免費。之後想換職業要 {change['price']:,} 風幣。")
        else:
            lines.append(f"💰 花費 **{change['price']:,} 風幣**，剩下 {max(p['gold'] - change['price'], 0):,}")
            lines.append(f"⏳ {change['cooldown_days']} 天內不能再轉職")
        if job != svc.player_job(p):
            lines.append(f"{nw['icon']} {p['plot_count']} 格{w['plot']} → {p['plot_count']} 格{nw['plot']}，等級不變")
            old = sum(n for i, n in self.db.inventory_map(g, owner).items() if i.startswith("crop:"))
            if old:
                lines.append(f"🎒 背包裡的 {old} 個產物會保留，但別的職業的產物只能賣，不能加工或交任務")
        e.description = "\n".join(lines)
        for tier, label_ in ((1, "初級"), (2, "中級"), (3, "高級")):
            e.add_field(name=f"{label_}加工品", value="\n".join(
                f"{r['emoji']} {r['name']}" for r in svc.job_recipes(self.content, job).values() if r["tier"] == tier))
        e.add_field(name=f"{nw['icon']} {nw['product']}", inline=False, value="、".join(
            f"{c['emoji']}{c['name']}（{fmt_duration(c['grow_hours'] * svc.HOUR)}）"
            for c in svc.job_crops(self.content, job).values()))
        confirm = (self._btn("jobinit", owner, job, label=f"確定當{self.content.jobs[job]['name']}", emoji="✅",
                             style=discord.ButtonStyle.success, row=0) if first else
                   self._btn("jobgo", owner, job, label=f"確定轉職（{change['price']:,} 風幣）", emoji="⚠️",
                             style=discord.ButtonStyle.danger, row=0))
        return e, [confirm, self._btn("hall", owner, label="取消", emoji="⬅️", row=0)]

    def _render_shop(self, snap, g, owner, now, arg):
        p, w = snap["player"], self._words(snap)
        inv = [i for i in self.db.inventory(g, owner) if not i["item_id"].startswith(("goods:", "packet:"))]  # 加工品在貿易商賣，紅包不能賣
        common = [i for i in inv if not i["rare"]]
        rare = [i for i in inv if i["rare"]]
        crop_total = sum(i["total"] for i in common)
        e = discord.Embed(title="🏪 商店", color=discord.Color.gold())

        def listing(items, limit=10):
            lines = [f"{i['emoji']} {i['name']} ×{i['qty']} — {i['total']:,} 風幣" for i in items[:limit]]
            if len(items) > limit:
                lines.append(f"…還有 {len(items) - limit} 種物品")
            return "\n".join(lines)

        if not inv:
            e.add_field(name="🎒 可賣出", value=f"背包是空的，去{w['harvest']}一些{w['product']}吧！", inline=False)
        if crop_total:
            e.add_field(name=f"🧺 普通產物（共 {crop_total:,} 風幣）",
                        value=listing(common), inline=False)
        if rare:
            e.add_field(name=f"⭐ 稀有物品（共 {sum(i['total'] for i in rare):,} 風幣）", value=listing(rare), inline=False)
        plot_price = svc.next_plot_price(self.content, p["plot_count"])
        nxt_pick = svc.next_pickaxe(self.content, p["pickaxe_lv"])
        e.add_field(name=f"🟫 {w['plot']}", value=f"{p['plot_count']} / {self.max_plots} 格"
                    + (f"，下一格 {plot_price:,} 風幣" if plot_price
                       else "（已全部解鎖）" if p["plot_count"] >= self.max_plots else "（目前無法解鎖）"))
        e.add_field(name=f"{w['tool_emoji']} {w['tool']}", value=f"Lv{p['pickaxe_lv']}"
                    + (f"，升級 {nxt_pick['price']:,} 風幣" + (f"\n下一級：{nxt_pick['unlocks']}" if nxt_pick.get("unlocks") else "")
                       if nxt_pick else "（最高等級）"))
        tiers_cfg = self.content.settings["plot_tiers"]
        upgrades = []  # (slot, 目前等級, 下一級)
        if p["plot_count"] >= tiers_cfg["require_plots"]:
            lines = []
            for slot in range(1, p["plot_count"] + 1):
                cur = snap["tiers"].get(slot, 1)
                nxt = svc.next_plot_tier(self.content, cur)
                cur_name = svc.plot_tier(self.content, cur)["name"] or "一般"
                if nxt:
                    upgrades.append((slot, cur_name, nxt))
                    lines.append(f"`{slot}` {cur_name} → {nxt['emoji']}{nxt['name']}（{w['harvest']} ×{nxt['yield_mult']}）{nxt['price']:,} 風幣")
                else:
                    lines.append(f"`{slot}` {self._tier_tag(cur).strip()}（已滿級）")
            e.add_field(name=f"⬆️ {w['plot']}升級", value="\n".join(lines), inline=False)
        else:
            e.add_field(name=f"⬆️ {w['plot']}升級", inline=False,
                        value=f"擁有 {tiers_cfg['require_plots']} 格後開放（目前 {p['plot_count']} 格）："
                              + "、".join(f"{t['name']} ×{t['yield_mult']}" for t in tiers_cfg["tiers"]))
        e.set_footer(text=f"💰 你有 {p['gold']:,} 風幣 · 稀有物品：金色／巨大／彩虹產物")
        items = []
        if inv:
            options = [discord.SelectOption(label=f"{'⭐' if i['rare'] else ''}{i['name']} ×{i['qty']}"[:100],
                                            value=i["item_id"], emoji=i["emoji"],
                                            description=f"賣出全部，共 {i['total']:,} 風幣")
                       for i in inv[:25]]
            items.append(TownSelect("sell", owner, options=options, placeholder="選擇要賣出的物品", row=0))
        items += [
            self._btn("sellcrops", owner,
                      label=f"賣出普通產物（{crop_total:,} 風幣）" if crop_total else "沒有普通產物",
                      emoji="🧺", style=discord.ButtonStyle.success, disabled=not crop_total, row=1),
            self._btn("sellall", owner, label="全部賣出（含稀有）", emoji="💰", disabled=not inv, row=1),
        ]
        if upgrades:
            options = [discord.SelectOption(label=f"第 {slot} 格：{cur} → {nxt['name']}（{nxt['price']:,} 風幣）",
                                            value=str(slot), emoji=nxt["emoji"],
                                            description=f"之後這一格{w['harvest']} ×{nxt['yield_mult']}")
                       for slot, cur, nxt in upgrades]
            items.append(TownSelect("plotup", owner, options=options, placeholder=f"⬆️ 選擇要升級的{w['plot']}", row=2))
        items += [
            self._btn("unlock", owner, label=f"解鎖{w['plot']}（{plot_price:,} 風幣）" if plot_price else f"{w['plot']}已滿",
                      emoji="🟫", disabled=plot_price is None, row=3),
            self._btn("pickaxe", owner, label=f"{w['tool']} Lv{nxt_pick['level']}（{nxt_pick['price']:,} 風幣）" if nxt_pick else f"{w['tool']}已滿級",
                      emoji=w["tool_emoji"], disabled=nxt_pick is None, row=3),
            self._back(owner, row=3),
        ]
        return e, items

    def _render_workshop(self, snap, g, owner, now, arg):
        p, w = snap["player"], self._words(snap)
        W = self.content.workshop
        recipes = svc.job_recipes(self.content, svc.player_job(p))
        e = discord.Embed(title=f"🏭 {p['name']} 的工坊", color=BROWN)
        if not p["workshop_slots"]:
            e.description = (f"把{w['product']}做成更值錢的**加工品**，再拿去「🧳 貿易商」賣。\n"
                             f"{w['overripe']}、{w['pest']}的{w['product']}也算全價，最適合拿來加工！\n"
                             f"解鎖工坊需要 **{W['unlock_price']:,} 風幣**。")
            e.add_field(name="配方預覽", inline=False, value="\n".join(
                f"{r['emoji']} {r['name']}（Lv{r['min_pickaxe']} {w['tool']}）" for r in recipes.values()))
            e.set_footer(text=f"💰 你有 {p['gold']:,} 風幣")
            return e, [
                self._btn("wsunlock", owner, label=f"解鎖工坊（{W['unlock_price']:,} 風幣）", emoji="🏭",
                          style=discord.ButtonStyle.success, row=0),
                self._back(owner, row=1),
            ]
        inv = self.db.inventory_map(g, owner)
        ws = snap["workshop"]
        max_slots = 1 + len(W["slots"])
        lines = []
        for s in range(1, max_slots + 1):
            row = ws.get(s)
            if s > p["workshop_slots"]:
                cfg = next(c for c in W["slots"] if c["slot"] == s)
                lines.append(f"`{s}` 🔒 未解鎖（{cfg['price']:,} 風幣）")
            elif not row:
                lines.append(f"`{s}` 🟫 空閒")
            else:
                r = W["recipes"][row["recipe_id"]]  # 轉職前開始做的可能是舊職業的配方
                state = (f"<t:{row['ready_at']}:R> 完成" if now < row["ready_at"] else "✅ 做好了，可以領取")
                lines.append(f"`{s}` {r['emoji']} {r['name']} — {state}")
        e.add_field(name="🔧 製作槽", value="\n".join(lines), inline=False)

        options, free = [], p["workshop_slots"] - len(ws)
        for tier, label in ((1, "初級配方"), (2, "中級配方"), (3, "高級配方")):
            group = [(rid, r) for rid, r in recipes.items() if r["tier"] == tier]
            if not group:
                continue
            need_lv = min(r["min_pickaxe"] for _, r in group)
            locked = p["pickaxe_lv"] < need_lv
            rows = []
            for rid, r in group:
                mats, short = [], []
                for inp, n in r["inputs"].items():
                    info, have = svc.input_info(self.content, inp), svc.input_have(inp, inv)
                    mats.append(f"{info['emoji']}{info['name']} ×{n}（有 {have}）")
                    if have < n:
                        short.append(f"{info['name']}×{n - have}")
                mark = "🔒" if locked else ("✅" if not short else "▫️")
                held = sum(n for i, n in inv.items() if n > 0 and i.startswith(f"goods:{rid}:"))
                rows.append(f"{mark} {r['emoji']} **{r['name']}** · {fmt_duration(r['hours'] * svc.HOUR)} · "
                            f"基準 {r['base_price']:,} 風幣 · 🎒 背包 {held} 個\n　{' ＋ '.join(mats)}")
                if not locked:
                    options.append(discord.SelectOption(
                        label=f"{r['name']}（{fmt_duration(r['hours'] * svc.HOUR)}）", value=rid, emoji=r["emoji"],
                        description=(("材料足夠" if not short else "還缺 " + "、".join(short))
                                     + f" · 基準 {r['base_price']:,} 風幣 · 背包 {held} 個")[:100]))
            head = label + (f"（🔒 需要 Lv{need_lv} {w['tool']}）" if locked else "")
            e.add_field(name=head, value="\n".join(rows)[:1024], inline=False)
        quals = W["qualities"]
        e.set_footer(text=f"{w['overripe']}、{w['pest']}的也算全價，先用品質最差的 · 有突變的不會被用掉\n品質（開始製作時決定）："
                          + " · ".join(f"{q['emoji']}{q['name']} {q['weight']:g}%（×{q['price_mult']:g}）" for q in quals.values()))
        done = any(now >= r["ready_at"] for r in ws.values())
        nxt = svc.next_workshop_slot(self.content, p["workshop_slots"])
        items = []
        if options:
            items.append(TownSelect("craft", owner, options=options, row=0, disabled=free <= 0,
                                    placeholder="🏭 選擇要製作的加工品" if free > 0 else "製作槽都在忙，等做好並領取後再來"))
        if nxt:
            slot_label = f"加製作槽（{nxt['price']:,} 風幣）"
        else:
            slot_label = "製作槽已滿"
        items += [
            self._btn("wscollect", owner, label="領取做好的加工品", emoji="📦", style=discord.ButtonStyle.success,
                      disabled=not done, row=1),
            self._btn("wsslot", owner, label=slot_label, emoji="🔧", disabled=nxt is None, row=1),
            self._btn("trader", owner, label="貿易商", emoji="🧳", row=2),
            self._btn("workshop", owner, label="重新整理", emoji="🔄", row=2),
            self._back(owner, row=2),
        ]
        return e, items

    def _render_trader(self, snap, g, owner, now, arg):
        sel, confirm = arg if isinstance(arg, tuple) else (arg, False)
        W = self.content.workshop
        quals, job = W["qualities"], svc.player_job(snap["player"])
        inv = self.db.inventory_map(g, owner)
        # 自己職業的配方，加上背包裡還有的其他加工品（轉職前做的、停產的）
        recipes = {rid: r for rid, r in W["recipes"].items()
                   if self.content.recipe_job.get(rid) == job or any(inv.get(f"goods:{rid}:{q}") for q in quals)}
        if sel not in recipes:
            sel, confirm = None, False
        reserve = self.db.quest_reserve(g, job, now)
        rng_pct = W["market"]["range_pct"]
        today = svc.market_day(now)
        pct = {rid: svc.market_pct(self.content, g, rid, today) for rid in recipes}
        price = {rid: {q: svc.goods_price(self.content, g, f"goods:{rid}:{q}", now) for q in quals} for rid in recipes}

        def arrow(v):
            return "📈" if v > 0 else "📉" if v < 0 else "➖"

        top = [r for r in sorted(recipes, key=lambda r: -pct[r]) if pct[r] > 0][:2]
        lines = [f"今天的收購價 · <t:{svc.next_day_start(now)}:R> 換行情",
                 ("📈 今天最好賣：" + "、".join(f"{recipes[r]['emoji']}{recipes[r]['name']} {pct[r]:+d}%" for r in top))
                 if top else "📉 今天沒有加工品漲價，不急著賣的話可以等明天"]
        for rid, r in recipes.items():
            trend = svc.market_trend(self.content, g, rid, now)
            spark = "".join(SPARK[round((v + rng_pct) / (2 * rng_pct) * (len(SPARK) - 1))] for v in trend)
            change = round(((100 + trend[-1]) / (100 + trend[-2]) - 1) * 100)
            held = [f"{q['emoji']}{q['name']}×{inv.get(f'goods:{rid}:{qid}', 0)}"
                    for qid, q in quals.items() if inv.get(f"goods:{rid}:{qid}", 0)]
            line2 = f"　`{spark}` 比昨天 {change:+d}% · " + ("持有 " + " / ".join(held) if held else "沒有持有")
            if reserve.get(rid):
                line2 += f" · 📜 任務需要 ×{reserve[rid]}"
            pick = "▶ " if rid == sel else ""
            lines.append(f"\n{pick}{r['emoji']} **{r['name']}** — **{price[rid]['normal']:,}** 風幣（{arrow(pct[rid])} {pct[rid]:+d}%）")
            lines.append(line2)
        e = discord.Embed(title="🧳 貿易商", color=BROWN, description="\n".join(lines))
        e.set_footer(text=f"加工品不會壞，可以等好價再賣 · 行情每天 ±{rng_pct}%，全伺服器一樣 · "
                          + " · ".join(f"{q['emoji']}{q['name']} ×{q['price_mult']:g}" for q in quals.values())
                          + "\n全賣和一鍵賣出會保留任務牆需要的數量（先保留普通品）")

        options = []
        for rid, r in recipes.items():
            total = sum(inv.get(f"goods:{rid}:{q}", 0) for q in quals)
            desc = " / ".join(f"{q['emoji']}{q['name']} {inv.get(f'goods:{rid}:{qid}', 0)}" for qid, q in quals.items())
            if reserve.get(rid):
                desc = f"📜 任務需要 ×{reserve[rid]} · " + desc
            options.append(discord.SelectOption(
                label=f"{r['name']} · 今日 {price[rid]['normal']:,}（{pct[rid]:+d}%）· 持有 {total}", value=rid,
                emoji=r["emoji"], description=desc[:100], default=rid == sel))
        items = [TownSelect("trader", owner, options=options, placeholder="選擇要賣的加工品", row=0)]
        if sel:
            can, kept = svc.goods_sellable(self.content, sel, inv, reserve.get(sel, 0))
            name = recipes[sel]["name"]

            def all_label(qid, prefix):
                n = can[qid]
                if not n:
                    return f"{prefix}：沒有可賣的" + ("（保留給任務）" if kept[qid] else "")
                return f"{prefix}全賣 {n} 個（{n * price[sel][qid]:,} 風幣）" + (f"・保留 {kept[qid]}" if kept[qid] else "")

            have_normal = inv.get(f"goods:{sel}:normal", 0)
            items.append(self._btn("gsellone", owner, sel, label=f"賣 1 個普通（{price[sel]['normal']:,} 風幣）", emoji="🪙",
                                   disabled=not have_normal, row=1))
            items.append(self._btn("gsellnormal", owner, sel, label=all_label("normal", "普通"), emoji="💰",
                                   style=discord.ButtonStyle.success, disabled=not can["normal"], row=1))
            items.append(self._btn("gsellfine", owner, sel, label=all_label("fine", "精緻"), emoji="✨",
                                   style=discord.ButtonStyle.success, disabled=not can["fine"], row=1))
            if confirm and can["perfect"]:
                items.append(self._btn("gsellperfok", owner, sel,
                                       label=f"確定賣出 {can['perfect']} 個完美{name}？（{can['perfect'] * price[sel]['perfect']:,} 風幣）",
                                       emoji="⚠️", style=discord.ButtonStyle.danger, row=1))
            else:
                items.append(self._btn("gsellperf", owner, sel, label=all_label("perfect", "完美"), emoji="🌟",
                                       disabled=not can["perfect"], row=1))
        rising = 0
        for rid in recipes:
            if pct[rid] > 0:
                rising += svc.goods_sellable(self.content, rid, inv, reserve.get(rid, 0))[0]["normal"] * price[rid]["normal"]
        items += [
            self._btn("gsellup", owner, sel,
                      label=f"賣出今日上漲的普通品（{rising:,} 風幣）" if rising else "今天沒有上漲的普通品可賣",
                      emoji="📈", style=discord.ButtonStyle.primary, disabled=not rising, row=2),
            self._btn("trader", owner, sel, label="重新整理", emoji="🔄", row=2),
            self._btn("workshop", owner, label="工坊", emoji="🏭", row=2),
            self._back(owner, row=2),
        ]
        return e, items

    def _render_rank(self, snap, g, owner, now, arg):
        kinds = dict(RANK_KINDS)
        ev = ev_svc.current_event(self.content, now) if self._is_activity_guild(g) else None
        if ev and ev["type"] == "redpacket":  # 活動期間才有的榜，排第一個，用活動名稱
            kinds = {"packet": (ev["emoji"], ev["name"], "風點"), **kinds}
        kind = arg if arg in kinds else "assets"
        emoji, title, unit = kinds[kind]
        rows = self.act.redpacket.leaderboard(g, ev) if kind == "packet" else self.db.leaderboard(g, kind, now)
        lines = [f"{MEDALS[i] if i < 3 else f'`{i + 1}.`'} {self.content.jobs[svc.player_job(r)]['emoji']} <@{r['user_id']}> — {r['v']:,} {unit}" for i, r in enumerate(rows)]
        e = discord.Embed(title=f"🏆 {title}排行榜", color=discord.Color.gold(),
                          description="\n".join(lines) if lines else "還沒有人上榜，快去努力吧！")
        if kind == "weekly":
            e.set_footer(text="本週收入每週一 00:00（台灣時間）重新計算")
        items = [self._btn("rank", owner, k, label=t, emoji=em,
                           style=discord.ButtonStyle.primary if k == kind else discord.ButtonStyle.secondary,
                           disabled=k == kind, row=i // 5)
                 for i, (k, (em, t, _)) in enumerate(kinds.items())]
        items.append(self._back(owner, row=1))
        return e, items

    def _render_quest(self, snap, g, owner, now, arg):
        quests = self.content.quests
        rars = quests["rarities"]
        job, w = svc.player_job(snap["player"]), self._words(snap)
        board = self.db.quest_board(g, job)
        inv = self.db.inventory_map(g, owner)
        e = discord.Embed(title=f"📜 {svc.job_label(self.content, job)}的任務牆", color=discord.Color.from_rgb(166, 124, 82))
        buttons = []
        for slot in range(1, quests["slots"] + 1):
            q = board.get(slot)
            row = 0 if slot <= 3 else 1
            can = False
            if not q or q["status"] == "expired":
                head, value = f"{slot}. ⏳ 準備中", "新任務馬上出現"
            else:
                rar = rars[q["rarity"]]
                head = f"{slot}. {rar['emoji']} {rar['name']}任務 · 🪙 {self._reward_text(q, now)}"
                if q["status"] == "done":
                    nxt = q["completed_at"] + svc.quest_cooldown(self.content)
                    value = f"✅ 已被 <@{q['completed_by']}> 完成 · 新任務 <t:{nxt}:R> 出現"
                elif now >= q["expires_at"]:
                    value = "⌛ 已過期，新任務馬上出現"
                else:
                    ok, have, take = svc.allocate(self.content, q["requirements"], inv)
                    can = ok
                    lines = []
                    for r, h in zip(q["requirements"], have):
                        info = svc.requirement_info(self.content, r["match"])
                        mark = "✅" if h >= r["qty"] else "▫️"
                        owned = svc.requirement_owned(self.content, r["match"], inv)
                        unfresh = svc.requirement_unfresh(self.content, r["match"], inv)
                        extra = f"，另有 {unfresh} 個不新鮮的不能交" if unfresh else ""
                        lines.append(f"{mark} {info['emoji']} {info['name']} ×{r['qty']}（你有 {owned}{extra}）")
                    if ok and svc.has_wildcard(q["requirements"]):
                        lines.append(f"💰 你現在交付可得 **{svc.quest_reward(self.content, q, take):,}{self._mult_text(now)} 風幣**")
                    value = "\n".join(lines) + f"\n⌛ <t:{q['expires_at']}:R> 過期"
            e.add_field(name=head, value=value, inline=False)
            buttons.append(self._btn("questgo", owner, str(q["id"]) if q else None, label=f"交付 {slot}", emoji="📦",
                                     style=discord.ButtonStyle.success if can else discord.ButtonStyle.secondary,
                                     disabled=not can, row=row) if q else
                           self._btn("quest", owner, f"wait{slot}", label=f"交付 {slot}", emoji="📦",
                                     disabled=True, row=row))
        e.set_footer(text=f"被完成的格子 {quests['cooldown_minutes']} 分鐘後補上新任務 · {w['product']}只收 100% 新鮮的 · "
                          f"「任意」需求依實際交出的東西計價，先交最貴的")
        return e, buttons + [
            self._btn("quest", owner, label="重新整理", emoji="🔄", row=2),
            self._back(owner, row=2),
        ]

    @staticmethod
    def _title_name(a):
        """成就頁顯示的名稱；限定稱號加上「－2027新春限定」（裝備在小鎮標題時不加）。"""
        return a["name"] + (f"－{a['suffix']}" if a.get("suffix") else "")

    def _render_ach(self, snap, g, owner, now, arg):
        p = snap["player"]
        earned = self.db.achievements(g, owner)
        stats = self.db.player_stats(g, owner)
        achs = self.content.achievements
        cur = achs.get(p.get("title") or "")
        e = discord.Embed(title=f"🏅 {p['name']} 的成就", color=discord.Color.gold(),
                          description="目前稱號：" + (f"{cur['emoji']} **{cur['name']}**" if cur else "（未裝備）"))
        for cat, label in ACH_CATEGORIES.items():
            lines = []
            for aid, a in achs.items():
                if a["category"] != cat or (a.get("retired") and aid not in earned):
                    continue
                if aid in earned:
                    lines.append(f"✅ {a['emoji']} **{self._title_name(a)}** — {a['desc']}")
                else:
                    lines.append(f"🔒 {a['emoji']} {a['name']} — {a['desc']}"
                                 f"（{min(stats.get(a['stat'], 0), a['count']):,}/{a['count']:,}）")
            if lines:
                done = sum(1 for aid, a in achs.items() if a["category"] == cat and aid in earned)
                total = sum(1 for aid, a in achs.items() if a["category"] == cat and (aid in earned or not a.get("retired")))
                e.add_field(name=f"{label}（{done}/{total}）", value="\n".join(lines)[:1024], inline=False)
        e.set_footer(text=f"已解鎖 {len(earned)} / {sum(1 for aid, a in achs.items() if aid in earned or not a.get('retired'))} · 裝備的稱號會顯示在你的小鎮標題")
        items = []
        if earned:
            # Select 最多 25 個選項，所以先選分類再選稱號（每類最多 24 個，Content 載入時檢查）
            mine = {}
            for aid, a in achs.items():
                if aid in earned:
                    mine.setdefault(a["category"], []).append(aid)
            cats = [c for c in ACH_CATEGORIES if c in mine]
            cat = arg if arg in cats else cur["category"] if cur and cur["category"] in cats else cats[0]
            items.append(TownSelect("achcat", owner, placeholder="選擇稱號分類", row=0, options=[
                discord.SelectOption(label=ACH_CATEGORIES[c].split(" ", 1)[1], value=c, emoji=ACH_CATEGORIES[c].split(" ", 1)[0],
                                     description=f"{len(mine[c])} 個稱號", default=c == cat) for c in cats]))
            options = [discord.SelectOption(label="不顯示稱號", value="none", emoji="➖")]
            options += [discord.SelectOption(label=self._title_name(achs[aid]), value=aid, emoji=achs[aid]["emoji"],
                                             description=achs[aid]["desc"], default=aid == p.get("title"))
                        for aid in mine[cat]]
            items.append(TownSelect("title", owner, cat, options=options, placeholder="選擇要裝備的稱號", row=1))
        items.append(self._back(owner, row=2))
        return e, items

    def _render_bag(self, snap, g, owner, now, arg):
        ev = ev_svc.current_event(self.content, now) if self._is_activity_guild(g) else None
        items = []
        if ev and ev["type"] == "redpacket":
            held = sum(self.act.redpacket.state(g, owner, ev, now)["packets"].values())
            if held:
                items += self._open_packet_buttons(owner, held, "_bag", 0)
        return self.render_bag(g, owner, now), items + [self._back(owner, row=1)]

    def render_bag(self, g, owner, now):
        inv = self.db.inventory(g, owner, now)
        e = discord.Embed(title="🎒 你的背包", color=GREEN)
        if not inv:
            e.description = "背包是空的。收成和加工得到的東西都會放在這裡。"
            return e
        lines = [f"{i['emoji']} {'⭐' if i['rare'] else ''}{i['name']} ×{i['qty']} — "
                 + ("打開可以得到風點" if i["item_id"].startswith("packet:") else f"單價 {i['price']:,} 風幣") for i in inv]
        e.description = "\n".join(lines)[:4000]
        e.set_footer(text=f"總價值約 {sum(i['total'] for i in inv):,} 風幣 · 產物到「🏪 商店」賣，"
                              "加工品到「🧳 貿易商」賣（價格是今天的行情）")
        return e


async def setup(bot):
    await bot.add_cog(TownCog(bot))
