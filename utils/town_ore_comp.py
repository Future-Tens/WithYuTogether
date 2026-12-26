"""v1.6 移除共用礦坑時的一次性補償：把玩家的礦石與進行中的礦坑行程換成風幣。

只在 TownDB 啟動時使用。mines.json、ores.json 也只剩這裡會讀；
確認正式機補償完成後，這個檔案、兩個 JSON 和 town_mining 表可以一起刪掉。
"""
import json
import os
import random

RARE_MULT = {1: 1, 2: 1.5, 3: 2}   # 舊十字鎬等級的稀有機率倍率
CHEST_GOLD = (100, 300)            # 舊寶箱的風幣範圍


def load(content_dir="data/town"):
    """回傳 (礦物單價 {ore_id: 風幣}, 礦坑路線)。"""
    def read(name):
        with open(os.path.join(content_dir, name), "r", encoding="utf-8") as f:
            return json.load(f)
    return {k: o["sell_price"] for k, o in read("ores.json").items()}, read("mines.json")


def trip_value(prices, trip, pickaxe_lv, rng=random):
    """一趟行程挖完的價值（礦石＋寶箱），照移除前的規則抽。"""
    entries = [e for e in trip["loot"] if e.get("min_pickaxe", 1) <= pickaxe_lv]
    weights = [e["weight"] * (RARE_MULT[pickaxe_lv] if e.get("rare") else 1) for e in entries]
    total = 0
    for _ in range(trip["rolls"]):
        if rng.random() < trip["chest_chance"]:
            total += rng.randint(*CHEST_GOLD)
        else:
            total += prices[rng.choices(entries, weights)[0]["item"]]
    return total


def compensate(conn, add_gold, now, rng=random):
    """在呼叫端的交易裡執行。換完就刪掉礦石與行程，所以重複執行不會重複發。
    add_gold(conn, guild_id, user_id, 風幣, 原因, now)。回傳 {(guild_id, user_id): 風幣}。"""
    ores = conn.execute("SELECT guild_id, user_id, item_id, qty FROM town_inventory WHERE item_id LIKE 'ore:%'").fetchall()
    trips = conn.execute("""SELECT m.guild_id, m.user_id, m.trip_id, p.pickaxe_lv FROM town_mining m
                            JOIN town_players p ON p.guild_id = m.guild_id AND p.user_id = m.user_id""").fetchall()
    if not ores and not trips:
        return {}
    prices, mines = load()
    paid = {}
    for r in ores:
        key = (r["guild_id"], r["user_id"])
        paid[key] = paid.get(key, 0) + prices[r["item_id"].split(":")[1]] * r["qty"]
    for r in trips:
        key = (r["guild_id"], r["user_id"])
        paid[key] = paid.get(key, 0) + trip_value(prices, mines[r["trip_id"]], r["pickaxe_lv"], rng)
    for (g, u), gold in paid.items():
        add_gold(conn, g, u, gold, "ore_comp", now)
    conn.execute("DELETE FROM town_inventory WHERE item_id LIKE 'ore:%'")
    conn.execute("DELETE FROM town_mining")
    return paid
