"""期間活動與公共設施的規則：排程、抽題、捐獻用的物品與價值。不碰 Discord、不碰 DB。"""
import random

from utils import town_service as svc

FACILITY_SLOTS = ("crop", "ore", "goods")  # 公共設施的三項需求，順序就是畫面上的順序


# ==========================================
# 🎪 期間活動排程
# ==========================================

def event_bounds(ev):
    """(開始, 結束) 的 Unix 秒數；start / end 是台灣時間當天 00:00。"""
    return svc.day_start(ev["start"]), svc.day_start(ev["end"])


def current_event(content, now):
    """現在正在進行的活動（start ≤ now < end），沒有就回傳 None。"""
    for ev in content.events["schedule"]:
        start, end = event_bounds(ev)
        if start <= now < end:
            return {**ev, "start_at": start, "end_at": end}
    return None


def ended_events(content, now):
    """已經結束的活動 id（給結算用）。"""
    return [ev["id"] for ev in content.events["schedule"] if event_bounds(ev)[1] <= now]


def event_by_id(content, event_id):
    ev = next((e for e in content.events["schedule"] if e["id"] == event_id), None)
    if ev is None:
        return None
    start, end = event_bounds(ev)
    return {**ev, "start_at": start, "end_at": end}


# ==========================================
# 🏛️ 公共設施
# ==========================================
# 需求的 match：crop:<作物>（只收沒突變的，任何新鮮度）、ore:<礦物>、goods:<配方>（任何品質）。

def roll_facility(content, rng=random):
    """抽一座新設施：建築名稱，以及作物、礦物、加工品各一種和數量。"""
    f = content.events["facility"]
    building = rng.choice(f["buildings"])
    pools = {"crop": f["crop_pool"], "ore": f["ore_pool"], "goods": f["goods_pool"]}
    reqs = [{"slot": slot, "match": f"{slot}:{rng.choice(pools[slot])}", "qty": rng.randint(*f["qty"][slot]),
             "donated": 0} for slot in FACILITY_SLOTS]
    return {"building": building["name"], "emoji": building["emoji"], "requirements": reqs}


def building_emoji(content, name):
    return next((b["emoji"] for b in content.events["facility"]["buildings"] if b["name"] == name), "🏛️")


def donation_candidates(content, match, inventory):
    """背包裡可以捐給這項需求的物品，依使用順序排好：
    作物用沒突變的、百分比最低的先用；加工品先用普通的；礦物就是 ore:<id>。"""
    kind, iid = match.split(":")
    if kind == "ore":
        return [match] if inventory.get(match, 0) > 0 else []
    if kind == "crop":
        items = [i for i in inventory if i.startswith(f"crop:{iid}:normal:") and inventory[i] > 0]
        return sorted(items, key=lambda i: int(i.split(":")[3]))
    order = svc.quality_order(content)
    items = [f"goods:{iid}:{q}" for q in order if inventory.get(f"goods:{iid}:{q}", 0) > 0]
    return items


def donation_have(content, match, inventory):
    return sum(inventory[i] for i in donation_candidates(content, match, inventory))


def donation_value(content, item_id):
    """貢獻度：物品的基準價。作物一律算 100% 新鮮的價格（過熟、有蟲也算全價）。"""
    parts = item_id.split(":")
    if parts[0] == "crop":
        item_id = f"crop:{parts[1]}:{parts[2]}:100"
    return svc.item_info(content, item_id)["price"]


def requirement_label(content, match):
    """{name, emoji}：畫面上顯示的需求名稱。"""
    kind, iid = match.split(":")
    if kind == "ore":
        o = content.ores[iid]
        return {"name": o["name"], "emoji": o["emoji"]}
    if kind == "crop":
        c = content.crops[iid]
        return {"name": c["name"], "emoji": c["emoji"]}
    r = content.workshop["recipes"][iid]
    return {"name": r["name"], "emoji": r["emoji"]}


def facility_reward(content, value):
    """設施完成（或活動結束）時，貢獻度換算成的風幣。"""
    return int(round(value * content.events["facility"]["reward_mult"]))
