"""活躍點數、楓之谷虛寶兌換、期間活動（公共設施）的資料表與 SQL。
跟小鎮共用同一個資料庫與交易（TownDB.tx），每個動作一樣是一個 BEGIN IMMEDIATE 交易。"""
import json
import random

from utils import event_service as ev_svc
from utils import town_service as svc
from utils.redpacket_db import RedpacketDB
from utils.town_service import TownError

SCHEMA = [
    # 本月活躍點數；month 不是本月就當成 0（懶惰歸零，不用排程）
    """CREATE TABLE IF NOT EXISTS activity_points (
        guild_id TEXT, user_id TEXT, month TEXT, points INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (guild_id, user_id))""",
    # 各來源今天已經拿到的點數，用來套每日上限
    """CREATE TABLE IF NOT EXISTS activity_daily (
        guild_id TEXT, user_id TEXT, day TEXT, kind TEXT, points INTEGER NOT NULL,
        PRIMARY KEY (guild_id, user_id, day, kind))""",
    """CREATE TABLE IF NOT EXISTS activity_prizes (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        guild_id TEXT, name TEXT, emoji TEXT, monthly_qty INTEGER, cost INTEGER,
        created_at INTEGER, deleted_at INTEGER)""",
    # character = 兌換當下的伺服器暱稱；delivered_at 為 NULL = 待發放
    """CREATE TABLE IF NOT EXISTS activity_redemptions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        guild_id TEXT, user_id TEXT, prize_id INTEGER, month TEXT, day TEXT, character TEXT,
        cost INTEGER, created_at INTEGER, delivered_at INTEGER, delivered_by TEXT)""",
    "CREATE INDEX IF NOT EXISTS idx_activity_redemptions ON activity_redemptions (guild_id, prize_id, month)",
    """CREATE TABLE IF NOT EXISTS event_runs (
        guild_id TEXT, event_id TEXT, started_at INTEGER, settled_at INTEGER,
        PRIMARY KEY (guild_id, event_id))""",
    # 公共設施：status open / done / settled；requirements 是 [{slot, match, qty, donated}]
    """CREATE TABLE IF NOT EXISTS event_facilities (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        guild_id TEXT, event_id TEXT, building TEXT, requirements TEXT,
        status TEXT NOT NULL DEFAULT 'open', created_at INTEGER, completed_at INTEGER)""",
    "CREATE INDEX IF NOT EXISTS idx_event_facilities ON event_facilities (guild_id, event_id, id)",
    """CREATE TABLE IF NOT EXISTS event_donations (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        guild_id TEXT, facility_id INTEGER, user_id TEXT, slot TEXT, item_id TEXT,
        value INTEGER, created_at INTEGER)""",
    "CREATE INDEX IF NOT EXISTS idx_event_donations ON event_donations (facility_id, user_id)",
]


def create_tables(conn):
    for stmt in SCHEMA:
        conn.execute(stmt)


def _month_points(conn, g, u, month):
    row = conn.execute("SELECT month, points FROM activity_points WHERE guild_id=? AND user_id=?", (g, u)).fetchone()
    return row["points"] if row and row["month"] == month else 0


def add_points(conn, content, g, u, kind, now):
    """在呼叫端的交易裡加活躍點數，回傳實際加了幾點（到每日上限就是 0）。"""
    cfg = content.activity["points"][kind]
    day, month = svc.day_key(now), svc.month_key(now)
    row = conn.execute("SELECT points FROM activity_daily WHERE guild_id=? AND user_id=? AND day=? AND kind=?",
                       (g, u, day, kind)).fetchone()
    got = row["points"] if row else 0
    gain = min(cfg["each"], cfg["daily"] - got)
    if gain <= 0:
        return 0
    conn.execute("""INSERT INTO activity_daily (guild_id, user_id, day, kind, points) VALUES (?,?,?,?,?)
                    ON CONFLICT (guild_id, user_id, day, kind) DO UPDATE SET points = points + excluded.points""",
                 (g, u, day, kind, gain))
    conn.execute("""INSERT INTO activity_points (guild_id, user_id, month, points) VALUES (?,?,?,?)
                    ON CONFLICT (guild_id, user_id) DO UPDATE SET
                        points = CASE WHEN month = excluded.month THEN points + excluded.points ELSE excluded.points END,
                        month = excluded.month""",
                 (g, u, month, gain))
    return gain


class ActivityDB:
    """活躍系統與期間活動。town 是 TownDB（共用連線、交易與風幣／背包工具）。"""

    def __init__(self, town):
        self.town = town
        self.content = town.content
        with town.tx() as conn:
            create_tables(conn)
        self.redpacket = RedpacketDB(town)

    # ==========================================
    # 🎁 活躍點數與獎品
    # ==========================================

    def seed_prizes(self, guild_id, now):
        """這個伺服器從來沒有獎品（包含刪掉的）時，建立 activity.json 的第一批獎品。"""
        g = str(guild_id)
        with self.town.tx() as conn:
            if conn.execute("SELECT 1 FROM activity_prizes WHERE guild_id=?", (g,)).fetchone():
                return False
            for p in self.content.activity["initial_prizes"]:
                conn.execute("""INSERT INTO activity_prizes (guild_id, name, emoji, monthly_qty, cost, created_at)
                                VALUES (?,?,?,?,?,?)""", (g, p["name"], p["emoji"], p["monthly_qty"], p["cost"], now))
        return True

    @staticmethod
    def _prizes(conn, g, month):
        rows = conn.execute(
            """SELECT p.*, (SELECT COUNT(*) FROM activity_redemptions r
                            WHERE r.guild_id = p.guild_id AND r.prize_id = p.id AND r.month = ?) AS used
               FROM activity_prizes p WHERE p.guild_id=? AND p.deleted_at IS NULL ORDER BY p.id""",
            (month, g)).fetchall()
        return [{**dict(r), "remaining": max(r["monthly_qty"] - r["used"], 0)} for r in rows]

    def prizes(self, guild_id, now):
        """目前的獎品（不含刪掉的），附本月剩餘數量。"""
        with self.town.read() as conn:
            return self._prizes(conn, str(guild_id), svc.month_key(now))

    def status(self, guild_id, user_id, now):
        """活躍畫面需要的資料。"""
        g, u = str(guild_id), str(user_id)
        day, month = svc.day_key(now), svc.month_key(now)
        with self.town.read() as conn:
            daily = {r["kind"]: r["points"] for r in conn.execute(
                "SELECT kind, points FROM activity_daily WHERE guild_id=? AND user_id=? AND day=?", (g, u, day))}
            today = {r["prize_id"] for r in conn.execute(
                "SELECT prize_id FROM activity_redemptions WHERE guild_id=? AND user_id=? AND day=?", (g, u, day))}
            history = [dict(r) for r in conn.execute(
                """SELECT r.*, p.name, p.emoji FROM activity_redemptions r
                   JOIN activity_prizes p ON p.id = r.prize_id
                   WHERE r.guild_id=? AND r.user_id=? ORDER BY r.id DESC LIMIT 5""", (g, u))]
            return {"points": _month_points(conn, g, u, month), "daily": daily, "today": today,
                    "prizes": self._prizes(conn, g, month), "history": history}

    def add_prize(self, guild_id, name, emoji, monthly_qty, cost, now):
        g = str(guild_id)
        if monthly_qty < 1 or cost < 1:
            raise TownError("每月數量和所需點數都要大於 0。")
        with self.town.tx() as conn:
            n = conn.execute("SELECT COUNT(*) FROM activity_prizes WHERE guild_id=? AND deleted_at IS NULL",
                             (g,)).fetchone()[0]
            if n >= self.content.activity["max_prizes"]:
                raise TownError(f"獎品最多 {self.content.activity['max_prizes']} 個，請先刪掉不用的獎品。")
            cur = conn.execute("""INSERT INTO activity_prizes (guild_id, name, emoji, monthly_qty, cost, created_at)
                                  VALUES (?,?,?,?,?,?)""", (g, name, emoji, monthly_qty, cost, now))
            return cur.lastrowid

    def delete_prize(self, guild_id, prize_id, now):
        """軟刪除：畫面不再顯示，但還沒發放的兌換紀錄會留著。回傳獎品資料。"""
        g = str(guild_id)
        with self.town.tx() as conn:
            row = conn.execute("SELECT * FROM activity_prizes WHERE id=? AND guild_id=? AND deleted_at IS NULL",
                               (prize_id, g)).fetchone()
            if not row:
                raise TownError("找不到這個獎品，可能已經被刪掉了。")
            conn.execute("UPDATE activity_prizes SET deleted_at=? WHERE id=?", (now, prize_id))
            return dict(row)

    def _check_redeem(self, conn, g, u, prize_id, now):
        """兌換前的檢查，回傳 (獎品, 本月點數)。"""
        month, day = svc.month_key(now), svc.day_key(now)
        prize = next((p for p in self._prizes(conn, g, month) if p["id"] == prize_id), None)
        if prize is None:
            raise TownError("這個獎品已經下架了，請重新打開活躍畫面。")
        if prize["remaining"] <= 0:
            raise TownError(f"{prize['name']}這個月已經被換完了，下個月 1 號會補貨。")
        if conn.execute("SELECT 1 FROM activity_redemptions WHERE guild_id=? AND user_id=? AND prize_id=? AND day=?",
                        (g, u, prize_id, day)).fetchone():
            raise TownError(f"你今天已經兌換過{prize['name']}了，明天再來吧！")
        points = _month_points(conn, g, u, month)
        if points < prize["cost"]:
            raise TownError(f"活躍點數不夠：需要 {prize['cost']} 點，你只有 {points} 點。")
        return prize, points

    def check_redeem(self, guild_id, user_id, prize_id, now):
        with self.town.read() as conn:
            return self._check_redeem(conn, str(guild_id), str(user_id), prize_id, now)[0]

    def redeem(self, guild_id, user_id, prize_id, character, now):
        """兌換：同一個交易裡檢查庫存、每日次數、點數，扣點並寫紀錄。回傳 {prize, remaining, points}。"""
        g, u = str(guild_id), str(user_id)
        with self.town.tx() as conn:
            prize, points = self._check_redeem(conn, g, u, prize_id, now)
            month = svc.month_key(now)
            conn.execute("UPDATE activity_points SET points=?, month=? WHERE guild_id=? AND user_id=?",
                         (points - prize["cost"], month, g, u))
            conn.execute("""INSERT INTO activity_redemptions
                            (guild_id, user_id, prize_id, month, day, character, cost, created_at)
                            VALUES (?,?,?,?,?,?,?,?)""",
                         (g, u, prize_id, month, svc.day_key(now), character, prize["cost"], now))
        return {"prize": prize, "remaining": prize["remaining"] - 1, "points": points - prize["cost"]}

    def pending(self, guild_id, limit=25):
        """還沒發放的兌換（舊的在前）。"""
        with self.town.read() as conn:
            return [dict(r) for r in conn.execute(
                """SELECT r.*, p.name, p.emoji FROM activity_redemptions r
                   JOIN activity_prizes p ON p.id = r.prize_id
                   WHERE r.guild_id=? AND r.delivered_at IS NULL ORDER BY r.id LIMIT ?""", (str(guild_id), limit))]

    def pending_count(self, guild_id):
        with self.town.read() as conn:
            return conn.execute("SELECT COUNT(*) FROM activity_redemptions WHERE guild_id=? AND delivered_at IS NULL",
                                (str(guild_id),)).fetchone()[0]

    def deliver(self, guild_id, redemption_id, admin_id, now):
        """標成已發放，回傳那筆紀錄（含獎品名稱）。"""
        g = str(guild_id)
        with self.town.tx() as conn:
            row = conn.execute(
                """SELECT r.*, p.name, p.emoji FROM activity_redemptions r
                   JOIN activity_prizes p ON p.id = r.prize_id WHERE r.id=? AND r.guild_id=?""",
                (redemption_id, g)).fetchone()
            if not row:
                raise TownError("找不到這筆兌換紀錄。")
            if row["delivered_at"] is not None:
                raise TownError(f"這筆已經由 <@{row['delivered_by']}> 標成已發放了。")
            conn.execute("UPDATE activity_redemptions SET delivered_at=?, delivered_by=? WHERE id=?",
                         (now, str(admin_id), redemption_id))
            return dict(row)

    # ==========================================
    # 🏛️ 期間活動：公共設施
    # ==========================================

    def _open_facility(self, conn, g, event_id, now, rng):
        """目前這期活動正在蓋的設施，沒有就開一座新的。"""
        row = conn.execute("SELECT * FROM event_facilities WHERE guild_id=? AND event_id=? AND status='open' "
                           "ORDER BY id DESC LIMIT 1", (g, event_id)).fetchone()
        if row:
            return {**dict(row), "requirements": json.loads(row["requirements"])}
        fac = ev_svc.roll_facility(self.content, rng)
        cur = conn.execute("""INSERT INTO event_facilities (guild_id, event_id, building, requirements, created_at)
                              VALUES (?,?,?,?,?)""",
                           (g, event_id, fac["building"], json.dumps(fac["requirements"]), now))
        return {"id": cur.lastrowid, "guild_id": g, "event_id": event_id, "building": fac["building"],
                "requirements": fac["requirements"], "status": "open", "created_at": now, "completed_at": None}

    @staticmethod
    def _contributions(conn, facility_id):
        """[(user_id, name, 貢獻度)]，貢獻高的在前。"""
        return [(r["user_id"], r["name"], r["v"]) for r in conn.execute(
            """SELECT d.user_id, p.name, SUM(d.value) AS v FROM event_donations d
               LEFT JOIN town_players p ON p.guild_id = d.guild_id AND p.user_id = d.user_id
               WHERE d.facility_id=? GROUP BY d.user_id ORDER BY v DESC, MIN(d.id)""", (facility_id,))]

    def _pay_facility(self, conn, g, fac, status, now):
        """依貢獻發風幣並結束這座設施。回傳 [(user_id, name, 貢獻度, 風幣)]。"""
        payouts = []
        for uid, name, value in self._contributions(conn, fac["id"]):
            gold = ev_svc.facility_reward(self.content, value)
            if gold > 0:   # reward_mult = 0 時不發風幣，只結算貢獻
                self.town._add_gold(conn, g, uid, gold, "facility", now)
            payouts.append((uid, name, value, gold))
        conn.execute("UPDATE event_facilities SET status=?, completed_at=? WHERE id=?", (status, now, fac["id"]))
        return payouts

    def facility(self, guild_id, user_id, event, now, rng=random):
        """公共設施畫面需要的資料（沒有正在蓋的就開一座新的）。"""
        g, u = str(guild_id), str(user_id)
        with self.town.tx() as conn:
            fac = self._open_facility(conn, g, event["id"], now, rng)
            built = conn.execute("SELECT COUNT(*) FROM event_facilities WHERE guild_id=? AND event_id=? AND status='done'",
                                 (g, event["id"])).fetchone()[0]
            contrib = self._contributions(conn, fac["id"])
            inv = self.town._inventory_map(conn, g, u)
            row = conn.execute("SELECT points FROM activity_daily WHERE guild_id=? AND user_id=? AND day=? AND kind='event'",
                               (g, u, svc.day_key(now))).fetchone()
        mine = next((v for uid, _, v in contrib if uid == u), 0)
        return {"facility": fac, "built": built, "top": contrib[:3], "mine": mine, "donors": len(contrib),
                "inventory": inv, "event_points": row["points"] if row else 0}

    def donate(self, guild_id, user_id, event, slot, now, rng=random):
        """捐一次（per_click 個）給目前的設施。需求都湊齊就發風幣並開下一座。
        回傳 {item_id, qty, value, points, building, completed: None 或 {building, payouts, next}}。"""
        g, u = str(guild_id), str(user_id)
        per_click = self.content.events["facility"]["per_click"]
        with self.town.tx() as conn:
            self.town._player(conn, g, u)
            fac = self._open_facility(conn, g, event["id"], now, rng)
            req = next((r for r in fac["requirements"] if r["slot"] == slot), None)
            if req is None:
                raise TownError("這個按鈕已經失效了，請重新打開公共設施。")
            label = ev_svc.requirement_label(self.content, req["match"])
            if req["donated"] >= req["qty"]:
                raise TownError(f"{label['name']}已經湊齊了，捐其他項目吧！")
            n = min(per_click, req["qty"] - req["donated"])
            inv = self.town._inventory_map(conn, g, u)
            take, left = {}, n
            for item_id in ev_svc.donation_candidates(self.content, req["match"], inv):
                k = min(left, inv[item_id])
                take[item_id] = k
                left -= k
                if not left:
                    break
            if left:
                extra = "（過熟和突變的產物不能捐）" if req["match"].startswith("crop:") else ""
                raise TownError(f"背包裡沒有可以捐的{label['emoji']}{label['name']}{extra}。")
            self.town._take_items(conn, g, u, take)
            value = 0
            for item_id, k in take.items():
                v = ev_svc.donation_value(self.content, item_id) * k
                value += v
                conn.execute("""INSERT INTO event_donations (guild_id, facility_id, user_id, slot, item_id, value, created_at)
                                VALUES (?,?,?,?,?,?,?)""", (g, fac["id"], u, slot, item_id, v, now))
            req["donated"] += n
            conn.execute("UPDATE event_facilities SET requirements=? WHERE id=?",
                         (json.dumps(fac["requirements"]), fac["id"]))
            points = add_points(conn, self.content, g, u, "event", now)
            completed = None
            if all(r["donated"] >= r["qty"] for r in fac["requirements"]):
                payouts = self._pay_facility(conn, g, fac, "done", now)
                nxt = self._open_facility(conn, g, event["id"], now, rng)
                completed = {"building": fac["building"], "payouts": payouts, "next": nxt["building"]}
        return {"item_ids": take, "qty": n, "value": value, "points": points, "building": fac["building"],
                "completed": completed}

    def event_tick(self, guild_id, now):
        """每分鐘呼叫一次：活動剛開始就記下來，已結束的活動結算。
        回傳 {"started": [event...], "settled": [{event, built, building, payouts}]}，給呼叫端發公告；
        紅包活動的 settled 是 {event, top}。"""
        g = str(guild_id)
        out = {"started": [], "settled": []}
        cur = ev_svc.current_event(self.content, now)
        with self.town.tx() as conn:
            if cur and not conn.execute("SELECT 1 FROM event_runs WHERE guild_id=? AND event_id=?",
                                        (g, cur["id"])).fetchone():
                conn.execute("INSERT INTO event_runs (guild_id, event_id, started_at) VALUES (?,?,?)", (g, cur["id"], now))
                out["started"].append(cur)
            for eid in ev_svc.ended_events(self.content, now):
                run = conn.execute("SELECT * FROM event_runs WHERE guild_id=? AND event_id=?", (g, eid)).fetchone()
                ev = ev_svc.event_by_id(self.content, eid)
                table = "event_redpacket" if ev["type"] == "redpacket" else "event_facilities"
                has_fac = conn.execute(f"SELECT 1 FROM {table} WHERE guild_id=? AND event_id=? LIMIT 1",
                                       (g, eid)).fetchone()
                if (run and run["settled_at"] is not None) or (not run and not has_fac):
                    continue
                if run:
                    conn.execute("UPDATE event_runs SET settled_at=? WHERE guild_id=? AND event_id=?", (now, g, eid))
                else:
                    conn.execute("INSERT INTO event_runs (guild_id, event_id, started_at, settled_at) VALUES (?,?,?,?)",
                                 (g, eid, now, now))
                if ev["type"] == "redpacket":
                    out["settled"].append({"event": ev, "top": self.redpacket.settle(conn, g, ev, now)})
                    continue
                settled = {"event": ev, "building": None, "payouts": []}
                row = conn.execute("SELECT * FROM event_facilities WHERE guild_id=? AND event_id=? AND status='open'",
                                   (g, eid)).fetchone()
                if row:
                    fac = {**dict(row), "requirements": json.loads(row["requirements"])}
                    settled["building"] = fac["building"]
                    settled["payouts"] = self._pay_facility(conn, g, fac, "settled", now)
                settled["built"] = conn.execute(
                    "SELECT COUNT(*) FROM event_facilities WHERE guild_id=? AND event_id=? AND status='done'",
                    (g, eid)).fetchone()[0]
                out["settled"].append(settled)
        return out
