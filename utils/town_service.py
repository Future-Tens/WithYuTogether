"""小鎮遊戲規則：擲骰、產物狀態、計價、職業。不碰 Discord、不碰 DB。

四種職業（農夫、漁夫、牧場主、礦工）共用同一套「放進格子 → 等待 → 收成」的規則，
程式裡沿用 crop / plot / plant / harvest 這些名稱；畫面用詞由 jobs.json 的 words 決定。"""
import hashlib
import json
import os
import random
import unicodedata
from datetime import datetime, timedelta, timezone

# 台灣沒有日光節約時間，用固定 UTC+8 即可（不需要 tzdata）
TPE = timezone(timedelta(hours=8))
HOUR = 3600

# 作物狀態
GROWING, FRESH, OVERRIPE, WITHERED = "growing", "fresh", "overripe", "withered"

DEFAULT_JOB = "farmer"  # 還沒選職業（job 是 NULL）的玩家當作農夫


class TownError(Exception):
    """可以直接顯示給玩家看的錯誤訊息。"""


class Content:
    """data/town/*.json 的遊戲內容。"""

    def __init__(self, content_dir="data/town"):
        def load(name):
            with open(os.path.join(content_dir, name), "r", encoding="utf-8") as f:
                return json.load(f)

        self.crops = load("crops.json")
        self.mutations = load("mutations.json")
        self.settings = load("settings.json")
        self.quests = load("quests.json")
        self.achievements = load("achievements.json")
        self.workshop = load("workshop.json")
        self.activity = load("activity.json")
        self.events = load("events.json")
        self.festivals = load("festivals.json")
        self.codes = load("codes.json")
        self.jobs = load("jobs.json")["jobs"]
        self.job_change = load("jobs.json")["change"]
        self.crop_job = {c: j for j, info in self.jobs.items() for c in info["products"]}
        self.recipe_job = {r: j for j, info in self.jobs.items() for r in info["recipes"]}
        self._check_jobs()

    def _check_jobs(self):
        """內容有錯就直接停止載入，不要等玩家按到才壞。"""
        def need(ok, msg):
            if not ok:
                raise ValueError(f"data/town 內容錯誤：{msg}")
        recipes = self.workshop["recipes"]
        products = [c for info in self.jobs.values() for c in info["products"]]
        made = [r for info in self.jobs.values() for r in info["recipes"]]
        need(DEFAULT_JOB in self.jobs, f"jobs.json 沒有 {DEFAULT_JOB}")
        need(sorted(products) == sorted(self.crops), "每種產物必須剛好屬於一個職業")
        need(sorted(made) == sorted(r for r, v in recipes.items() if not v.get("retired")), "每種配方必須剛好屬於一個職業")
        cats = [a["category"] for a in self.achievements.values()]
        need(all(cats.count(c) <= 24 for c in cats), "每個成就分類最多 24 個（稱號選單放不下）")
        base = self.jobs[DEFAULT_JOB]
        for job, info in self.jobs.items():
            need(len(info["products"]) == len(base["products"]) and len(info["recipes"]) == len(base["recipes"]),
                 f"{job} 的產物或配方數量跟其他職業不同（任務池用編號對應）")
            need(set(info["words"]) == set(base["words"]), f"{job} 的 words 跟其他職業不一致")
            for rid in info["recipes"]:
                for inp in recipes[rid]["inputs"]:
                    kind, cid = inp.split(":")
                    need(kind == "crop" and self.crop_job.get(cid) == job, f"配方 {rid} 用了別的職業的材料 {inp}")


# ==========================================
# 🎁 兌換碼
# ==========================================

def _code_key(text):
    """比對用：不分大小寫與全形半形，忽略空白和前後的引號。"""
    return "".join(unicodedata.normalize("NFKC", text).split()).strip("\"'`“”「」").casefold()


def find_code(content, text):
    """玩家輸入的文字對應的兌換碼 id，沒有就回傳 None。"""
    key = _code_key(text)
    return next((cid for cid, c in content.codes.items() if _code_key(c["code"]) == key), None)


def code_reward_text(content, code):
    """獎勵的文字，例如「50,000 風幣」或「🧧紅包 ×5」。"""
    parts = [f"{code['gold']:,} 風幣"] if code.get("gold") else []
    for item_id, n in code.get("items", {}).items():
        info = item_info(content, item_id)
        parts.append(f"{info['emoji']}{info['name']} ×{n}")
    return "、".join(parts)


def code_has_packets(code):
    """紅包只有在舉辦紅包活動的伺服器才能打開，所以也只能領到那裡。"""
    return any(i.startswith("packet:") for i in code.get("items", {}))


def code_expired(code, now):
    """last_day 當天（台灣時間）結束前都能領；沒寫就沒有期限。"""
    return bool(code.get("last_day")) and day_key(now) > code["last_day"]


# ==========================================
# 🕒 時間
# ==========================================

def day_key(now):
    """台灣時間的日期字串，例如 2026-11-10。"""
    return datetime.fromtimestamp(now, TPE).date().isoformat()


def next_day_start(now):
    """下一個台灣時間 00:00 的 Unix 秒數。"""
    d = datetime.fromtimestamp(now, TPE).replace(hour=0, minute=0, second=0, microsecond=0)
    return int((d + timedelta(days=1)).timestamp())


def month_key(now):
    """台灣時間的月份字串，例如 2026-11。"""
    return day_key(now)[:7]


def next_month_start(now):
    """下個月 1 號 00:00（台灣時間）的 Unix 秒數。"""
    d = datetime.fromtimestamp(now, TPE)
    y, m = (d.year + 1, 1) if d.month == 12 else (d.year, d.month + 1)
    return int(datetime(y, m, 1, tzinfo=TPE).timestamp())


def day_start(day):
    """'YYYY-MM-DD'（台灣時間）當天 00:00 的 Unix 秒數。"""
    return int(datetime.fromisoformat(day).replace(tzinfo=TPE).timestamp())


def week_start(now):
    """本週一 00:00（台灣時間）的 Unix 秒數。"""
    d = datetime.fromtimestamp(now, TPE)
    monday = (d - timedelta(days=d.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
    return int(monday.timestamp())


# ==========================================
# 🏛️ 職業
# ==========================================

def player_job(player):
    return player["job"] or DEFAULT_JOB


def words(content, job):
    """這個職業的畫面用詞（jobs.json 的 words）。"""
    return content.jobs[job]["words"]


def job_label(content, job):
    return f"{content.jobs[job]['emoji']}{content.jobs[job]['name']}"


def job_crops(content, job):
    """{crop_id: crop}，照 jobs.json 的順序。"""
    return {c: content.crops[c] for c in content.jobs[job]["products"]}


def job_recipes(content, job):
    return {r: content.workshop["recipes"][r] for r in content.jobs[job]["recipes"]}


def is_newcomer(player, plots):
    """第一次開小鎮、還沒玩過的人：要先選職業。"""
    return player["job"] is None and not player["total_harvest"] and not plots


def job_cooldown_end(content, player):
    """下次可以付費轉職的時間；沒有付費轉職過回傳 0。"""
    if player["job_changed_at"] is None:
        return 0
    return player["job_changed_at"] + int(content.job_change["cooldown_days"] * 86400)


def job_blockers(content, player, plots, now):
    """現在不能換職業的原因（不含「選了同一個職業」）。第一次選擇免費，只看格子。"""
    out = []
    if player["job"] is not None:
        end = job_cooldown_end(content, player)
        if now < end:
            out.append(f"冷卻中，<t:{end}:R> 才能再轉職")
    if plots:
        out.append(f"第 {'、'.join(str(s) for s in sorted(plots))} 格還有東西，要先清空")
    if player["job"] is not None and player["gold"] < content.job_change["price"]:
        out.append(f"風幣不夠，還差 {content.job_change['price'] - player['gold']:,}")
    return out


# ==========================================
# 🌱 作物
# ==========================================

def _weighted(rng, pairs):
    """pairs: [(value, weight), ...]"""
    total = sum(w for _, w in pairs)
    r = rng.uniform(0, total)
    for value, w in pairs:
        r -= w
        if r <= 0:
            return value
    return pairs[-1][0]


def roll_mutation(content, rng=random, mult=1):
    """mult：變異機率的倍率（流星雨）；多出來的機率從 normal 扣。"""
    weights = {k: m["weight"] * (1 if k == "normal" else mult) for k, m in content.mutations.items()}
    weights["normal"] -= sum(weights.values()) - sum(m["weight"] for m in content.mutations.values())
    return _weighted(rng, list(weights.items()))


def better_mutation(content, a, b):
    return a if content.mutations[a]["rank"] >= content.mutations[b]["rank"] else b


def roll_planting(content, crop_id, now, rng=random, active=()):
    """種下時一次決定所有隨機結果。active 是進行中的慶典（流星雨、螢火蟲之夜在這裡生效）。"""
    mult = mutation_mult(content, active)
    firefly = "firefly" in active
    crop = content.crops[crop_id]
    grow = int(crop["grow_hours"] * HOUR)
    pest_at = None
    if not firefly and rng.random() < crop["pest_chance"]:
        pest_at = now + rng.randint(0, int(grow * crop["pest_window"]))
    return {
        "crop_id": crop_id,
        "planted_at": now,
        "ready_at": now + grow,
        "mutation": roll_mutation(content, rng, mult),
        "mutation_alt": roll_mutation(content, rng, mult),
        "pest_at": pest_at,
        "pest_cleared": 0,
        "watered_by": None,
        "fresh_mult": content.festivals["festivals"]["firefly"]["fresh_mult"] if firefly else 1,
    }


def grace_seconds(content, crop):
    return max(content.settings["freshness"]["min_grace_hours"], crop["grow_hours"]) * HOUR


def has_pest(plot, now):
    return plot["pest_at"] is not None and plot["pest_at"] <= now and not plot["pest_cleared"]


def effective_mutation(content, plot, now):
    """實際變異：澆過水取兩次較好的；有蟲則變異作廢。"""
    if has_pest(plot, now):
        return "normal"
    m = plot["mutation"]
    if plot["watered_by"]:
        m = better_mutation(content, m, plot["mutation_alt"])
    return m


def plot_state(content, plot, now):
    """回傳 (狀態, 下一個階段的時間點)。plot 必須有種東西。"""
    crop = content.crops[plot["crop_id"]]
    grace = grace_seconds(content, crop)
    ready = plot["ready_at"]
    overripe = ready + grace * (plot.get("fresh_mult") or 1)   # 螢火蟲之夜種的保持新鮮比較久
    if now < ready:
        return GROWING, ready
    if now < overripe:
        return FRESH, overripe
    if now < overripe + grace:
        return OVERRIPE, overripe + grace
    return WITHERED, None


NOTIFY_MODES = ["off", "each", "all"]  # 通知按鈕依序切換
NOTIFY_READY, NOTIFY_WARN = 1, 2       # town_plots.notified 的位元


def notify_events(content, mode, plots, now):
    """找出該私訊的事件。plots 是 {slot: plot}（只含有種東西的田），plot["notified"] 是已通知的位元。
    回傳 {"ready": [slot...], "all_ready": bool, "warn": [(slot, 過熟時間)...], "flags": {slot: 新位元}}。
    mode="all" 時要所有種了作物（未枯萎）的田都成熟才通知成熟；快過熟兩種模式都會通知。"""
    warn_secs = content.settings["notify"]["overripe_warn_minutes"] * 60
    ready, grown, warn, flags, all_grown, alive = [], [], [], {}, True, 0
    for s, p in sorted(plots.items()):
        bits = p.get("notified") or 0
        new = bits
        state, nxt = plot_state(content, p, now)
        if state == WITHERED:
            new = NOTIFY_READY | NOTIFY_WARN
        else:
            alive += 1
            if state == GROWING:
                all_grown = False
            else:
                grown.append(s)
                if not bits & NOTIFY_READY:
                    ready.append(s)
            if state == OVERRIPE:
                new |= NOTIFY_WARN  # 已經過熟就不必再提醒
            elif state == FRESH and now >= nxt - warn_secs and not bits & NOTIFY_WARN:
                warn.append((s, nxt))
                new |= NOTIFY_WARN
        flags[s] = new
    if mode == "all":
        # 全部模式：等所有田都成熟，有新成熟的才發，訊息列出全部成熟的田
        ready = grown if all_grown and ready else []
    for s in ready:
        flags[s] |= NOTIFY_READY
    return {"ready": ready, "all_ready": mode == "all" and bool(ready), "warn": warn,
            "flags": {s: f for s, f in flags.items() if f != (plots[s].get("notified") or 0)}}


def harvest_result(content, plot, now):
    """回傳 ([(item_id, 數量), ...], 實際變異)，第一項是主要收成。只能在新鮮或過熟時呼叫。
    升級過的田（中型 ×2、大型 ×3）多出來的份量一律是普通作物，稀有作物的數量跟一般田一樣。"""
    state, _ = plot_state(content, plot, now)
    if state not in (FRESH, OVERRIPE):
        raise TownError("這格現在不能收成。")
    fresh = content.settings["freshness"]
    pct = 100
    if state == OVERRIPE:
        pct = pct * fresh["overripe_pct"] // 100
    if has_pest(plot, now):
        pct = pct * fresh["pest_pct"] // 100
    mut = effective_mutation(content, plot, now)
    crop = content.crops[plot["crop_id"]]
    tier = plot_tier(content, plot.get("tier") or 1)  # 以收成當下的田地等級為準
    base = crop["yield"] * content.mutations[mut]["yield_mult"]   # 跟一般田一樣（巨大作物照樣 ×2）
    extra = crop["yield"] * (tier["yield_mult"] - 1)               # 升級田多出來的份量
    if mut == "normal":
        return [(f"crop:{plot['crop_id']}:normal:{pct}", base + extra)], mut
    items = [(f"crop:{plot['crop_id']}:{mut}:{pct}", base)]
    if extra:
        items.append((f"crop:{plot['crop_id']}:normal:{pct}", extra))
    return items, mut


# ==========================================
# 🎆 全服慶典
# ==========================================
# active = {慶典 id: 結束時間}，只含進行中的（TownDB._festivals）。

def mutation_mult(content, active):
    return content.festivals["festivals"]["meteor"]["mutation_mult"] if "meteor" in active else 1


def festival_extra(content, active, tier, rng=random):
    """豐收祭：這次收成多收幾個（0 或 1）。"""
    if "harvest" not in active:
        return 0
    return 1 if rng.random() < content.festivals["festivals"]["harvest"]["extra_chance"][str(tier)] else 0


def special_festivals(content, now):
    """進行中的限時特別慶典（festivals.json 的 special）：所有伺服器自動開始，不能施放。
    start / end 是台灣時間當天 00:00，end 當天不算。"""
    return [{**f, "ends_at": day_start(f["end"])} for f in content.festivals["special"]
            if day_start(f["start"]) <= now < day_start(f["end"])]


def quest_mult(content, now):
    """任務風幣獎勵的倍率（特別慶典），平常是 1。交付當下計算。"""
    mult = 1
    for f in special_festivals(content, now):
        mult *= f.get("quest_mult", 1)
    return mult


def festival_end(content, festival, ends_at, now):
    """再施放一次之後的結束時間；會超過天數上限時回傳 None。"""
    end = max(ends_at or 0, now) + content.festivals["festivals"][festival]["days"] * 24 * HOUR
    return end if end <= now + content.festivals["max_days"] * 24 * HOUR else None


# ==========================================
# 🎒 物品
# ==========================================

def item_info(content, item_id):
    """回傳 {name, emoji, price}；price 是單價。"""
    parts = item_id.split(":")
    if parts[0] == "crop":
        _, crop_id, mut, pct = parts
        crop = content.crops[crop_id]
        m = content.mutations[mut]
        name = crop["name"]
        if m["label"]:
            name = f"{m['emoji']}{m['label']}{name}"
        if int(pct) < 100:
            name += f"（{pct}%）"
        price = crop["sell_price"] * m["price_mult"] * int(pct) // 100
        return {"name": name, "emoji": crop["emoji"], "price": price}
    if parts[0] == "goods":
        # 加工品的 price 是不含行情的基準價（任務獎勵用這個）；貿易商收購價另外乘上當天行情
        _, rid, q = parts
        r, qual = content.workshop["recipes"][rid], content.workshop["qualities"][q]
        name = f"{qual['emoji']}{qual['name']}{r['name']}" if q != "normal" else r["name"]
        return {"name": name, "emoji": r["emoji"], "price": goods_base_price(content, rid, q)}
    if parts[0] == "packet":  # 活動的紅包：不能賣，只能打開
        m = content.mutations[parts[2]]
        return {"name": f"{m['emoji']}{m['label']}紅包", "emoji": "🧧", "price": 0}
    raise KeyError(item_id)


def is_rare_item(item_id):
    """稀有物品：有變異的產物（金色、巨大、彩虹）或高品質加工品。一鍵賣出時會保留。"""
    return item_id.split(":")[2] != "normal"


# ==========================================
# 🛠️ 工具
# ==========================================
# 每種職業叫不同名字（鋤頭、釣竿…），等級都存在 town_players.pickaxe_lv，用來解鎖配方。

def next_pickaxe(content, level):
    return next((p for p in content.settings["pickaxe"] if p["level"] == level + 1), None)


# ==========================================
# 📅 簽到與升級
# ==========================================

def checkin_reward(content, new_total):
    """回傳 (每日風幣, 里程碑風幣)。"""
    c = content.settings["checkin"]
    return c["daily"], c["milestones"].get(str(new_total), 0)


BASE_TIER = {"tier": 1, "name": "", "emoji": "", "yield_mult": 1}


def plot_tier(content, tier):
    """田地等級資訊；1 是一般田。"""
    if tier <= 1:
        return BASE_TIER
    return next(t for t in content.settings["plot_tiers"]["tiers"] if t["tier"] == tier)


def next_plot_tier(content, tier):
    """下一級田地；已是最高級回傳 None。"""
    return next((t for t in content.settings["plot_tiers"]["tiers"] if t["tier"] == tier + 1), None)


def next_plot_price(content, plot_count):
    """下一塊田的價格；已滿回傳 None。"""
    return next((p["price"] for p in content.settings["plots"] if p["level"] == plot_count + 1), None)


# ==========================================
# 🏭 工坊與貿易商
# ==========================================
# 加工品的物品 id：goods:<配方>:<品質>。品質在開始製作時就擲好存起來，領取時才揭曉。

def quality_order(content):
    """品質由低到高：normal, fine, perfect。"""
    return list(content.workshop["qualities"])


def goods_base_price(content, recipe_id, quality):
    q = content.workshop["qualities"][quality]
    return int(round(content.workshop["recipes"][recipe_id]["base_price"] * q["price_mult"]))


def roll_quality(content, rng=random):
    return _weighted(rng, [(k, q["weight"]) for k, q in content.workshop["qualities"].items()])


def recipe_input_items(content, recipe_id, inventory):
    """配方要扣的物品：{item_id: qty}，或材料不夠時回傳 (None, 缺少清單 [(input, 缺幾個)])。
    只用沒有突變的產物（任何新鮮度都算全價），從品質最差（百分比最低）的開始用。"""
    take, missing = {}, []
    for inp, need in content.workshop["recipes"][recipe_id]["inputs"].items():
        cands = sorted((i for i in inventory if i.startswith(f"{inp}:normal:")), key=lambda i: int(i.split(":")[3]))
        left = need
        for i in cands:
            n = min(left, inventory.get(i, 0) - take.get(i, 0))
            if n > 0:
                take[i] = take.get(i, 0) + n
                left -= n
            if left == 0:
                break
        if left:
            missing.append((inp, left))
    return (take, []) if not missing else (None, missing)


def input_have(inp, inventory):
    """背包裡有多少可以當作這項材料的東西。"""
    return sum(q for i, q in inventory.items() if i.startswith(f"{inp}:normal:"))


def input_info(content, inp):
    src = content.crops[inp.split(":")[1]]
    return {"name": src["name"], "emoji": src["emoji"]}


def next_workshop_slot(content, slots):
    """下一個製作槽的價格資訊；已滿回傳 None。"""
    return next((s for s in content.workshop["slots"] if s["slot"] == slots + 1), None)


def market_pct(content, guild_id, recipe_id, day):
    """某伺服器某天某加工品的行情（百分比，-range ~ +range）。用雜湊決定，同一天同一伺服器都一樣，過去幾天也能重算。"""
    rng_pct = content.workshop["market"]["range_pct"]
    h = hashlib.sha256(f"{guild_id}:{day}:{recipe_id}".encode()).digest()
    return int.from_bytes(h[:8], "big") % (2 * rng_pct + 1) - rng_pct


def market_day(now, days_ago=0):
    return day_key(now - days_ago * 86400)


def market_trend(content, guild_id, recipe_id, now):
    """近 N 天（舊 → 今天）的行情百分比。"""
    n = content.workshop["market"]["trend_days"]
    return [market_pct(content, guild_id, recipe_id, market_day(now, d)) for d in range(n - 1, -1, -1)]


def goods_price(content, guild_id, item_id, now):
    """貿易商今天的收購單價。"""
    _, rid, q = item_id.split(":")
    pct = market_pct(content, guild_id, rid, market_day(now))
    return int(round(content.workshop["recipes"][rid]["base_price"]
                     * content.workshop["qualities"][q]["price_mult"] * (100 + pct) / 100))


def goods_sellable(content, recipe_id, inventory, reserve):
    """全賣時每種品質能賣幾個：任務需要的數量從普通開始保留（跟交任務時的扣法一樣）。
    回傳 ({quality: 可賣數量}, {quality: 保留數量})。"""
    left, sellable, kept = reserve, {}, {}
    for q in quality_order(content):
        have = inventory.get(f"goods:{recipe_id}:{q}", 0)
        k = min(have, left)
        left -= k
        sellable[q], kept[q] = have - k, k
    return sellable, kept


# ==========================================
# 📜 任務牆
# ==========================================
# 需求的 match 格式：crop:<crop>:<mutation>、crop:*<職業>:<mutation>（該職業的任意產物）、goods:<配方>（任何品質）。
# quests.json 的任務池四種職業共用：crop:@3:... 是該職業的第 3 種產物，goods:@1 是第 1 種配方，crop:*:... 是任意產物；
# 抽到時由 resolve_match 換成真正的 id 再存進資料庫。改版前存下來的 crop:*:... 都是農夫的。
# 作物只收 100% 新鮮的（過熟、有蟲的不算）。加工品先交普通的（allocate 從便宜的開始扣）。

def resolve_match(content, match, job):
    """把任務池的編號換成這個職業的產物或配方。"""
    parts = match.split(":")
    if parts[1] == "*":
        parts[1] = f"*{job}"
    elif parts[1].startswith("@"):
        ids = content.jobs[job]["products" if parts[0] == "crop" else "recipes"]
        parts[1] = ids[int(parts[1][1:]) - 1]
    return ":".join(parts)


def _wild_job(token):
    """'*fisher' → 'fisher'；舊格式的 '*' → 農夫。"""
    return token[1:] or DEFAULT_JOB


def requirement_info(content, match):
    """回傳 {name, emoji, price}；任意產物的 price 取該職業最便宜的那種。"""
    parts = match.split(":")
    if parts[0] == "goods":
        return item_info(content, f"{match}:normal")
    _, crop_id, mut = parts
    if not crop_id.startswith("*"):
        return item_info(content, f"crop:{crop_id}:{mut}:100")
    job = _wild_job(crop_id)
    m, info = content.mutations[mut], content.jobs[job]
    price = min(item_info(content, f"crop:{c}:{mut}:100")["price"] for c in info["products"])
    return {"name": f"任意{m['emoji']}{m['label']}{info['words']['product']}", "emoji": info["emoji"], "price": price}


def _crop_fits(content, token, crop_id):
    """需求的產物欄位（id 或 *職業）是否包含這種產物。"""
    if token.startswith("*"):
        return content.crop_job[crop_id] == _wild_job(token)
    return token == crop_id


def requirement_matches(content, match, item_id):
    m, i = match.split(":"), item_id.split(":")
    if m[0] != i[0]:
        return False
    if m[0] == "goods":
        return i[1] == m[1]
    return _crop_fits(content, m[1], i[1]) and m[2] == i[2] and i[3] == "100"


def requirement_owned(content, match, inventory):
    """背包裡符合需求的數量（顯示用，不考慮其他需求會先扣掉的部分）。"""
    return sum(n for i, n in inventory.items() if n > 0 and requirement_matches(content, match, i))


def requirement_unfresh(content, match, inventory):
    """產物需求：背包裡同產物、同突變但不是 100% 新鮮的數量，這些不能交任務。"""
    m = match.split(":")
    if m[0] != "crop":
        return 0
    total = 0
    for i, n in inventory.items():
        p = i.split(":")
        if n > 0 and p[0] == "crop" and _crop_fits(content, m[1], p[1]) and m[2] == p[2] and p[3] != "100":
            total += n
    return total


def allocate(content, requirements, inventory):
    """inventory: {item_id: qty}。回傳 (是否足夠, 每項需求擁有的數量, 要扣的 {item_id: qty})。
    指定作物先扣，萬用需求最後扣。萬用需求從最貴的開始（獎勵依實際交出的計價），加工品從最便宜的品質開始。"""
    left = dict(inventory)
    have, take = [0] * len(requirements), {}
    order = sorted(range(len(requirements)), key=lambda k: "*" in requirements[k]["match"])
    for k in order:
        req = requirements[k]
        wild = "*" in req["match"]
        items = sorted((i for i in left if left[i] > 0 and requirement_matches(content, req["match"], i)),
                       key=lambda i: item_info(content, i)["price"], reverse=wild)
        need = req["qty"]
        for i in items:
            n = min(need, left[i])
            left[i] -= n
            take[i] = take.get(i, 0) + n
            have[k] += n
            need -= n
            if need == 0:
                break
    ok = all(h >= r["qty"] for h, r in zip(have, requirements))
    return ok, have, take


def roll_quest(content, job, now, rng=random):
    """替某個職業抽稀有度、需求與獎勵。回傳 {rarity, requirements, reward, created_at, expires_at}。"""
    q = content.quests
    rarity = _weighted(rng, [(k, r["weight"]) for k, r in q["rarities"].items()])
    template = rng.choice(q["pools"][rarity])
    merged = {}
    for spec in template:
        match = spec["match"] if isinstance(spec["match"], str) else rng.choice(spec["match"])
        match = resolve_match(content, match, job)
        merged[match] = merged.get(match, 0) + rng.randint(*spec["qty"])
    requirements = [{"match": m, "qty": n} for m, n in merged.items()]
    value = sum(requirement_info(content, r["match"])["price"] * r["qty"] for r in requirements)
    reward = _round_reward(value, q["rarities"][rarity]["reward_mult"])
    return {"rarity": rarity, "requirements": requirements, "reward": reward, "created_at": now,
            "expires_at": now + int(q["rarities"][rarity]["expire_hours"] * HOUR)}


def _round_reward(value, mult):
    return -(-int(value * mult) // 10) * 10  # 無條件進位到 10


def has_wildcard(requirements):
    return any("*" in r["match"] for r in requirements)


def quest_reward(content, quest, take):
    """實際獎勵：依交出物品的市價計算。任務上標示的 reward 是用最便宜作物算的最低值。"""
    value = sum(item_info(content, i)["price"] * n for i, n in take.items())
    mult = content.quests["rarities"][quest["rarity"]]["reward_mult"]
    return max(quest["reward"], _round_reward(value, mult))


def quest_cooldown(content):
    return int(content.quests["cooldown_minutes"] * 60)


def earned_achievements(content, stats):
    """stats: {統計名稱: 數值}。回傳已達成的成就 id（停發的 retired 成就不算）。"""
    return [aid for aid, a in content.achievements.items() if not a.get("retired") and stats.get(a["stat"], 0) >= a["count"]]


def activity_open(content):
    """activity.json 的 open：false 時活躍系統是「準備中」（不給點、按鈕停用）；給活躍點數的期間活動（公共設施）也不開。"""
    return bool(content.activity.get("open", True))
