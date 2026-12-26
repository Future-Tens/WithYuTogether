"""期間活動「紅包」：特別場地、開紅包、風點排名與結算。
跟活躍系統無關（風點不是活躍點數）；共用 TownDB 的交易、風幣與背包工具。"""
import random

from utils import event_service as ev_svc
from utils import town_service as svc
from utils.town_service import TownError

SCHEMA = [
    # 每人每期一列：特別場地（ready_at 為 NULL = 空著）與風點。新的一期是新的列，所以等級自動重置
    """CREATE TABLE IF NOT EXISTS event_redpacket (
        guild_id TEXT, event_id TEXT, user_id TEXT,
        level INTEGER NOT NULL DEFAULT 1, ready_at INTEGER, mutation TEXT,
        points INTEGER NOT NULL DEFAULT 0, opened INTEGER NOT NULL DEFAULT 0, scored_at INTEGER,
        PRIMARY KEY (guild_id, event_id, user_id))""",
]


class RedpacketDB:
    def __init__(self, town):
        self.town = town
        self.content = town.content
        with town.tx() as conn:
            for stmt in SCHEMA:
                conn.execute(stmt)

    # ---------- 內部工具 ----------

    def _row(self, conn, g, event_id, u):
        self.town._player(conn, g, u)
        conn.execute("INSERT OR IGNORE INTO event_redpacket (guild_id, event_id, user_id) VALUES (?,?,?)", (g, event_id, u))
        return dict(conn.execute("SELECT * FROM event_redpacket WHERE guild_id=? AND event_id=? AND user_id=?",
                                 (g, event_id, u)).fetchone())

    def _collect(self, conn, row, now, rng):
        """把做好的紅包收進背包並清空場地。回傳 {item_id: 數量}。"""
        g, u = row["guild_id"], row["user_id"]
        items = ev_svc.packet_harvest(self.content, row, self.town._festivals(conn, g, now), rng)
        for item_id, n in items.items():
            self.town._add_item(conn, g, u, item_id, n)
        conn.execute("UPDATE event_redpacket SET ready_at=NULL, mutation=NULL WHERE guild_id=? AND event_id=? AND user_id=?",
                     (g, row["event_id"], u))
        row["ready_at"] = row["mutation"] = None
        return items

    def _open(self, conn, row, take, now, rng):
        """打開紅包 {item_id: 數量}，回傳每個紅包的 {item_id, base, points}。"""
        g, u = row["guild_id"], row["user_id"]
        self.town._take_items(conn, g, u, take)
        rolls = []
        for item_id, n in take.items():
            for _ in range(n):
                base, points = ev_svc.packet_points(self.content, item_id, rng)
                rolls.append({"item_id": item_id, "base": base, "points": points})
        total = sum(r["points"] for r in rolls)
        conn.execute("""UPDATE event_redpacket SET points = points + ?, opened = opened + ?, scored_at = ?
                        WHERE guild_id=? AND event_id=? AND user_id=?""",
                     (total, len(rolls), now, g, row["event_id"], u))
        return rolls

    def _packets(self, conn, g, u):
        return {i: n for i, n in self.town._inventory_map(conn, g, u).items() if i.startswith("packet:") and n > 0}

    @staticmethod
    def _ranking(conn, g, event_id):
        """[{user_id, name, points}]：風點高的在前，同分時先達到的在前。"""
        return [dict(r) for r in conn.execute(
            """SELECT e.user_id, p.name, e.points FROM event_redpacket e
               LEFT JOIN town_players p ON p.guild_id = e.guild_id AND p.user_id = e.user_id
               WHERE e.guild_id=? AND e.event_id=? AND e.points > 0
               ORDER BY e.points DESC, e.scored_at, e.rowid""", (g, event_id))]

    # ---------- 玩家動作 ----------

    def state(self, guild_id, user_id, event, now):
        g, u = str(guild_id), str(user_id)
        with self.town.tx() as conn:
            row = self._row(conn, g, event["id"], u)
            ranking = self._ranking(conn, g, event["id"])
            return {**row, "packets": self._packets(conn, g, u), "top": ranking[:5], "players": len(ranking),
                    "rank": next((i for i, r in enumerate(ranking, 1) if r["user_id"] == u), None)}

    def start(self, guild_id, user_id, event, now, rng=random):
        """花風幣開始生產一次。回傳 {"ready_at", "cost"}。"""
        g, u = str(guild_id), str(user_id)
        cost = self.content.events["redpacket"]["plant_cost"]
        with self.town.tx() as conn:
            row = self._row(conn, g, event["id"], u)
            if row["ready_at"] is not None:
                raise TownError("特別場地還在使用中，先把紅包收起來吧。" if row["ready_at"] <= now
                                else f"還在生產中，<t:{row['ready_at']}:R> 完成。")
            ready = now + int(ev_svc.packet_level(self.content, row["level"])["hours"] * svc.HOUR)
            if ready > event["end_at"]:
                raise TownError("活動結束前來不及做好了，這次沒有扣風幣。")
            self.town._spend(conn, g, u, cost, "event_plant", now)
            mut = svc.roll_mutation(self.content, rng, svc.mutation_mult(self.content, self.town._festivals(conn, g, now)))
            conn.execute("UPDATE event_redpacket SET ready_at=?, mutation=? WHERE guild_id=? AND event_id=? AND user_id=?",
                         (ready, mut, g, event["id"], u))
        return {"ready_at": ready, "cost": cost}

    def harvest(self, guild_id, user_id, event, now, rng=random):
        g, u = str(guild_id), str(user_id)
        with self.town.tx() as conn:
            row = self._row(conn, g, event["id"], u)
            if row["ready_at"] is None or row["ready_at"] > now:
                raise TownError("現在沒有可以收的紅包。")
            return self._collect(conn, row, now, rng)

    def upgrade(self, guild_id, user_id, event, now):
        """升一級；正在生產的這次時間不變，下一次才變快。回傳新等級的設定。"""
        g, u = str(guild_id), str(user_id)
        with self.town.tx() as conn:
            row = self._row(conn, g, event["id"], u)
            nxt = ev_svc.packet_level(self.content, row["level"] + 1)
            if nxt is None:
                raise TownError("特別場地已經是最高等級了。")
            self.town._spend(conn, g, u, nxt["price"], "event_upgrade", now)
            conn.execute("UPDATE event_redpacket SET level=? WHERE guild_id=? AND event_id=? AND user_id=?",
                         (nxt["level"], g, event["id"], u))
        return nxt

    def open(self, guild_id, user_id, event, now, everything=False, rng=random):
        """開 1 個或全部紅包。回傳 {"rolls": [{item_id, base, points}...], "gained": 這次的風點, "points": 目前總風點}。"""
        g, u = str(guild_id), str(user_id)
        with self.town.tx() as conn:
            row = self._row(conn, g, event["id"], u)
            packets = self._packets(conn, g, u)
            if not packets:
                raise TownError("背包裡沒有紅包可以開。")
            take = packets if everything else {next(iter(sorted(packets, reverse=True))): 1}
            rolls = self._open(conn, row, take, now, rng)
        gained = sum(r["points"] for r in rolls)
        return {"rolls": rolls, "gained": gained, "points": row["points"] + gained}

    # ---------- 排程 ----------

    def settle(self, conn, g, event, now, rng=random):
        """活動結束（在呼叫端的交易裡）：收下已經做好的、開完所有剩下的紅包，再發前三名稱號。回傳前三名。"""
        for r in conn.execute("SELECT * FROM event_redpacket WHERE guild_id=? AND event_id=?", (g, event["id"])).fetchall():
            row = dict(r)
            if row["ready_at"] is not None and row["ready_at"] <= event["end_at"]:
                self._collect(conn, row, event["end_at"], rng)
            packets = self._packets(conn, g, row["user_id"])
            if packets:
                self._open(conn, row, packets, now, rng)
        top = self._ranking(conn, g, event["id"])[:len(event["titles"])]
        for r, aid in zip(top, event["titles"]):
            conn.execute("""INSERT OR IGNORE INTO town_achievements (guild_id, user_id, achievement_id, earned_at)
                            VALUES (?,?,?,?)""", (g, r["user_id"], aid, now))
            r["title"] = aid
        return top
