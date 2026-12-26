"""期間活動與公共設施的規則：排程、抽題、捐獻用的物品與價值。不碰 Discord、不碰 DB。"""
import random
from datetime import datetime

from utils import town_service as svc


# ==========================================
# 🎪 期間活動排程
# ==========================================

def event_bounds(ev):
    """(開始, 結束) 的 Unix 秒數；start / end 是台灣時間當天 00:00。"""
    return svc.day_start(ev["start"]), svc.day_start(ev["end"])


def _runs(content, ev):
    """公共設施會給活躍點數，所以活躍系統沒開放時不舉辦；其他活動不受影響。"""
    return ev["type"] != "facility" or svc.activity_open(content)


def current_event(content, now):
    """現在正在進行的活動（start ≤ now < end），沒有就回傳 None。"""
    for ev in content.events["schedule"]:
        start, end = event_bounds(ev)
        if start <= now < end and _runs(content, ev):
            return {**ev, "start_at": start, "end_at": end}
    return None


def event_dates(ev):
    """「2026/12/28～2027/2/10」：頭尾兩天都算在活動內（台灣時間）。"""
    days = [datetime.fromtimestamp(t, svc.TPE) for t in (ev["start_at"], ev["end_at"] - 1)]
    return "～".join(f"{d.year}/{d.month}/{d.day}" for d in days)


def ended_events(content, now):
    """已經結束的活動 id（給結算用）。"""
    return [ev["id"] for ev in content.events["schedule"] if event_bounds(ev)[1] <= now and _runs(content, ev)]


def event_by_id(content, event_id):
    ev = next((e for e in content.events["schedule"] if e["id"] == event_id), None)
    if ev is None:
        return None
    start, end = event_bounds(ev)
    return {**ev, "start_at": start, "end_at": end}


# ==========================================
# 🧧 紅包
# ==========================================

def packet_level(content, level):
    """特別場地某一級的設定 {level, hours, price, tier}；沒有這一級回傳 None。"""
    return next((lv for lv in content.events["redpacket"]["levels"] if lv["level"] == level), None)


def packet_harvest(content, row, active, rng=random):
    """收成得到的紅包 {item_id: 數量}。巨大 = 2 個普通紅包；豐收祭多出來的是普通紅包。"""
    mut = row["mutation"]
    kind = "normal" if mut == "giant" else mut
    items = {f"packet:red:{kind}": content.mutations[mut]["yield_mult"]}
    extra = svc.festival_extra(content, active, packet_level(content, row["level"])["tier"], rng)
    if extra:
        items["packet:red:normal"] = items.get("packet:red:normal", 0) + extra
    return items


def packet_points(content, item_id, rng=random):
    """打開一個紅包，回傳 (基值, 風點)；風點 = 基值 × 倍率，金色 ×3、彩虹 ×8（跟產物的價格倍率一樣）。"""
    table = content.events["redpacket"]["points"]
    base = rng.choices([p["points"] for p in table], [p["weight"] for p in table])[0]
    return base, base * content.mutations[item_id.split(":")[2]]["price_mult"]


# ==========================================
# 🏛️ 公共設施
# ==========================================
# 需求的 match：crop:<產物>（不收突變的和過熟的）、goods:<配方>（任何品質）。
# 每種職業各抽一種產物、一種加工品，slot 是 crop_<職業> / goods_<職業>。

def roll_facility(content, rng=random):
    """抽一座新設施：建築名稱，以及每種職業各一種產物和加工品。"""
    f = content.events["facility"]
    building = rng.choice(f["buildings"])
    reqs = []
    for job, info in content.jobs.items():
        recipes = [r for r in info["recipes"] if content.workshop["recipes"][r]["tier"] <= f["goods_max_tier"]]
        for kind, pool in (("crop", info["products"]), ("goods", recipes)):
            reqs.append({"slot": f"{kind}_{job}", "match": f"{kind}:{rng.choice(pool)}",
                         "qty": rng.randint(*f["qty"][kind]), "donated": 0})
    return {"building": building["name"], "emoji": building["emoji"], "requirements": reqs}


def building_emoji(content, name):
    return next((b["emoji"] for b in content.events["facility"]["buildings"] if b["name"] == name), "🏛️")


def donation_candidates(content, match, inventory):
    """背包裡可以捐給這項需求的物品，依使用順序排好：
    產物不收突變的和過熟的，有蟲但沒過熟的可以捐、而且先用；加工品先用普通的。"""
    kind, iid = match.split(":")
    if kind == "crop":
        order = [f"crop:{iid}:normal:{pct}" for pct in (content.settings["freshness"]["pest_pct"], 100)]
    else:
        order = [f"goods:{iid}:{q}" for q in svc.quality_order(content)]
    return [i for i in order if inventory.get(i, 0) > 0]


def donation_have(content, match, inventory):
    return sum(inventory[i] for i in donation_candidates(content, match, inventory))


def donation_value(content, item_id):
    """貢獻度：物品的基準價。產物一律算 100% 新鮮的價格（有蟲的也算全價）。"""
    parts = item_id.split(":")
    if parts[0] == "crop":
        item_id = f"crop:{parts[1]}:{parts[2]}:100"
    return svc.item_info(content, item_id)["price"]


def requirement_label(content, match):
    """{name, emoji}：畫面上顯示的需求名稱。"""
    kind, iid = match.split(":")
    src = content.crops[iid] if kind == "crop" else content.workshop["recipes"][iid]
    return {"name": src["name"], "emoji": src["emoji"]}


def facility_reward(content, value):
    """設施完成（或活動結束）時，貢獻度換算成的風幣。"""
    return int(round(value * content.events["facility"]["reward_mult"]))
