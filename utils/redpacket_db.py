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
        notify INTEGER NOT NULL DEFAULT 1, notified INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (guild_id, event_id, user_id))""",
]


# 紅包做好的私訊通知（跟一般場地的 town_players.notify 分開）；FAILED = 私訊失敗被自動關閉
NOTIFY_OFF, NOTIFY_ON, NOTIFY_FAILED = 0, 1, -1


class RedpacketDB:
    def __init__(self, town):
        self.town = town
        self.content = town.content
        with town.tx() as conn:
            for stmt in SCHEMA:
                conn.execute(stmt)
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(event_redpacket)")}
            if "notify" not in cols:
                conn.execute("ALTER TABLE event_redpacket ADD COLUMN notify INTEGER NOT NULL DEFAULT 1")
            if "notified" not in cols:
                conn.execute("ALTER TABLE event_redpacket ADD COLUMN notified INTEGER NOT NULL DEFAULT 0")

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
        """[{user_id, name, job, points}]：風點高的在前，同分時先達到的在前。"""
        return [dict(r) for r in conn.execute(
            """SELECT e.user_id, p.name, p.job, e.points FROM event_redpacket e
               LEFT JOIN town_players p ON p.guild_id = e.guild_id AND p.user_id = e.user_id
               WHERE e.guild_id=? AND e.event_id=? AND e.points > 0
               ORDER BY e.points DESC, e.scored_at, e.rowid""", (g, event_id))]

    # ---------- 玩家動作 ----------

    def state(self, guild_id, user_id, event, now):
        g, u = str(guild_id), str(user_id)
        with self.town.tx() as conn:
            row = self._row(conn, g, event["id"], u)
            ranking = self._ranking(conn, g, event["id"])
            return {**row, "packets": self._packets(conn, g, u),
                    "rank": next((i for i, r in enumerate(ranking, 1) if r["user_id"] == u), None)}

    def leaderboard(self, guild_id, event, limit=10):
        """風點排行，欄位跟 TownDB.leaderboard 一樣（v = 風點）。"""
        with self.town.read() as conn:
            return [{**r, "v": r["points"]} for r in self._ranking(conn, str(guild_id), event["id"])[:limit]]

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
            conn.execute("UPDATE event_redpacket SET ready_at=?, mutation=?, notified=0 WHERE guild_id=? AND event_id=? AND user_id=?",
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

    def toggle_notify(self, guild_id, user_id, event):
        """切換紅包做好的私訊通知，回傳切換後是不是開著。"""
        g, u = str(guild_id), str(user_id)
        with self.town.tx() as conn:
            new = NOTIFY_OFF if self._row(conn, g, event["id"], u)["notify"] == NOTIFY_ON else NOTIFY_ON
            conn.execute("UPDATE event_redpacket SET notify=? WHERE guild_id=? AND event_id=? AND user_id=?",
                         (new, g, event["id"], u))
        return new == NOTIFY_ON

    # ---------- 排程 ----------

    def pending_notifications(self, guild_id, event, now):
        """紅包剛做好、該私訊的 user_id，並標記為已通知。關掉通知的人也會標記，之後再打開時不會補發。"""
        g = str(guild_id)
        with self.town.tx() as conn:
            rows = conn.execute("""SELECT user_id, notify FROM event_redpacket
                                   WHERE guild_id=? AND event_id=? AND notified=0 AND ready_at<=?""",
                                (g, event["id"], now)).fetchall()
            if rows:
                conn.execute("UPDATE event_redpacket SET notified=1 WHERE guild_id=? AND event_id=? AND notified=0 AND ready_at<=?",
                             (g, event["id"], now))
        return [r["user_id"] for r in rows if r["notify"] == NOTIFY_ON]

    def notify_failed(self, guild_id, user_id, event):
        """私訊失敗：關掉紅包通知，活動頁面會顯示提醒。"""
        with self.town.tx() as conn:
            conn.execute("UPDATE event_redpacket SET notify=? WHERE guild_id=? AND event_id=? AND user_id=?",
                         (NOTIFY_FAILED, str(guild_id), event["id"], str(user_id)))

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
